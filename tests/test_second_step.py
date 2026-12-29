"""SPEC-17 (D-287): a second step at sign-in. An admin can require one from
everyone, and nothing goes around it.

The first test walks the code for everything that can issue a session, a token,
a grant or a link, and fails when one isn't on §6's table. The next ones walk
the same table with a correct password in hand.
"""
import ast
import base64
import hashlib
import json
import re
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from app import authn, confirm, demo, oauth, oidc, second_step, secretbox  # noqa: E402
from app import access_review, authn_routes, email as email_mod, trip_links  # noqa: E402
from app.auth import generate_key, hash_key  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (AccountEvent, ApiKey, Base, IngestBatch, MfaRecoveryCode,  # noqa: E402
                        OAuthClient, OAuthCode, OAuthGrant, PasswordResetToken,
                        PersonalApiToken, RefreshToken, ServerSetting, TravelerIdentity, Trip, TripLink,
                        TripMember, TripTraveler, User, UserMfa)

Base.metadata.create_all(engine)
PW = "correct horse"
KEY1, KEY2 = (base64.b64encode(bytes([n]) * 32).decode() for n in (1, 2))
CALLBACK = "https://client.example.test/cb"
_SETTINGS = ("second_step_required", "second_step_since", "second_step_env", "second_step_notice")


def _wipe():
    with SessionLocal() as s:
        ids = [i for (i,) in s.query(User.id).filter(User.username.like("st-%"))]
        for model in (UserMfa, MfaRecoveryCode, RefreshToken, OAuthCode, OAuthGrant,
                      PersonalApiToken, AccountEvent, PasswordResetToken, IngestBatch, ApiKey):
            s.query(model).filter(model.user_id.in_(ids)).delete(synchronize_session=False)
        s.query(OAuthClient).filter(OAuthClient.name == "st-client").delete()
        trips = [i for (i,) in s.query(Trip.id).filter(Trip.owner_id.in_(ids))]
        s.query(TripLink).filter(TripLink.trip_id.in_(trips)).delete(synchronize_session=False)
        s.query(TripMember).filter(TripMember.trip_id.in_(trips)).delete(synchronize_session=False)
        s.query(TripTraveler).filter(TripTraveler.trip_id.in_(trips)).delete(
            synchronize_session=False)
        s.query(Trip).filter(Trip.id.in_(trips)).delete(synchronize_session=False)
        s.query(TravelerIdentity).filter(TravelerIdentity.display_name == "Cy st").delete()
        s.query(User).filter(User.id.in_(ids)).delete(synchronize_session=False)
        s.query(ServerSetting).filter(ServerSetting.key.in_(_SETTINGS)).delete(
            synchronize_session=False)
        s.commit()


@pytest.fixture(autouse=True)
def mail(monkeypatch):
    """A server with sign-in on, a secrets key and working email. Returns the
    emails sent, as (to, subject, body)."""
    for name, value in {
            "auth_required": True, "auth_cookie_secure": False, "secrets_keys": f"v1:{KEY1}",
            "jwt_secret": "st-" + "x" * 40, "mfa_required": False, "oidc_enabled": False,
            "oidc_mfa_trusted": False, "auth_proxy_header_trust": False,
            "auth_proxy_mfa_trusted": False, "demo_mode": False, "public_base_url": "",
            "smtp_host": "smtp.example.test", "smtp_from": "rundere@example.test"}.items():
        monkeypatch.setattr(settings, name, value)
    sent = []
    monkeypatch.setattr(email_mod, "send_email",
                        lambda to, subject, body: sent.append((to, subject, body)) or True)
    # One moment for every code of a test. The server's clock moved on between two of them
    # made another, and the first was no longer the one just used.
    _held[:] = [time.time()]
    match = second_step._match
    monkeypatch.setattr(second_step, "_match",
                        lambda key, code, now=None: match(key, code, now or _held[0]))
    _forget_tries()
    _wipe()
    yield sent
    _wipe()


# --------------------------------------------------------------------------- helpers
def _forget_tries():
    for limiter in (authn_routes._login_by_ip, authn_routes._login_by_user, second_step._links,
                    second_step._passwords, second_step._reminders, second_step._made,
                    confirm._attempts, trip_links._told):
        limiter._hits.clear()
    for limiter in (second_step._codes, *second_step._ceilings.values()):
        limiter._seen.clear()


def _user(name, *, admin=False, **kw):
    kw = {"auth_source": "local", "password_hash": authn.hash_password(PW),
          "email": f"{name}@example.test", **kw}
    with SessionLocal() as s:
        u = User(username=name, is_admin=admin, **kw)
        s.add(u)
        s.commit()
        return u.id


def _require():
    with SessionLocal() as s:
        second_step._put(s, second_step._REQUIRED, "1")
        s.commit()


def _enrol(uid, *, proven=True):
    """Give `uid` a working second step; returns (key, recovery codes)."""
    with SessionLocal() as s:
        user = s.get(User, uid)
        key = second_step.begin(s, user)["key"].replace(" ", "")
        codes = second_step.finish(s, user, _code(key), replacing=False, proven=proven)
        assert len(set(codes)) == second_step.RECOVERY_CODES
        # The code just used is spent; let the next one be used right away.
        s.query(UserMfa).filter_by(user_id=uid).update({"last_step": None})
        s.commit()
    return key, codes


_held = [0.0]                       # when the codes below are made, and checked (`mail`)


def _code(key, at=None):
    return second_step.totp(base64.b32decode(key), int((at or _held[0]) // 30))


def _renew(uid):
    """As if thirty seconds had passed: the current code can be used again."""
    with SessionLocal() as s:
        s.query(UserMfa).filter_by(user_id=uid).update({"last_step": None})
        s.commit()


class _Browser(TestClient):
    """Sends a Users form's hidden field, as the page would: what the admin was
    shown just now, unless the test says what they had on screen."""
    _FORM = re.compile(r"/users/(security/require|[^/]+/(second-step/(confirm|clear|link)|"
                       r"reset-link|password-sign-in))$")

    def post(self, url, **kw):
        data = kw.get("data") or {}
        if self._FORM.match(str(url)) and "seen" not in data:
            shown = _shown(self, url)
            kw["data"] = {**data, "seen": shown} if shown is not None else data
        return super().post(url, **kw)


def _shown(c, url):
    form = re.search(rf'action="{re.escape(url)}".*?name="seen" value="(\w+)"',
                     c.get("/users").text, re.S)
    if form:
        return form.group(1)
    with SessionLocal() as s:                      # no such button: as if there were
        user = s.get(User, url.split("/")[2])
        return second_step.seen(s, user) if user is not None else None


def _browser():
    return _Browser(app, follow_redirects=False)


def _password(c, name, pw=PW, nxt="/account"):
    return c.post("/login", data={"username": name, "password": pw, "next": nxt})


def _signed_in(uid, *, mfa):
    c = _browser()
    with SessionLocal() as s:
        c.cookies.set(settings.auth_cookie_name, authn.issue_web_token(s.get(User, uid), mfa=mfa))
    return c


def _confirmed(uid, name, key=None):
    """A browser signed in with a second step that has just confirmed it's them."""
    c = _signed_in(uid, mfa=key is not None)
    data = {"next": "/users", "password": PW, "code": _code(key) if key else ""}
    r = c.post("/account/confirm", data=data)
    assert r.status_code == 303, r.text
    _renew(uid)
    return c


def _inside(c, headers=None):
    """Does this client reach anything? A page, the API, MCP."""
    page = c.get("/account", headers=headers).status_code == 200
    api = c.get("/api/v1/auth/me", headers=headers).status_code == 200
    return page or api or _mcp(c, headers) == 200


def _mcp(c, headers):
    return c.post("/mcp", headers={"accept": "application/json, text/event-stream",
                                   **(headers or {})},
                  json={"jsonrpc": "2.0", "id": 1, "method": "tools/list",
                        "params": {}}).status_code


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _link_in(mail):
    return re.search(r"([A-Za-z0-9_-]{43})(?:\n|$)", mail[-1][2]).group(1)


def _shown_key(html):
    return re.search(r"<code[^>]*>([A-Z2-7 ]{39})</code>", html).group(1).replace(" ", "")


# --------------------------------------------------------------------------- §8, first bullet: the table
# What makes a credential, or hands one over. A new caller of any of these has to
# be added here, against the row of SPEC-17 §6 it belongs to.
_PRIMITIVES = {
    "jwt_encode", "issue_web_token", "issue_access_token", "_token", "create_refresh_token",
    "set_session_cookie", "_open_session", "sign_in", "issue_access", "_issue_code",
    "create_code", "create_pat", "create_reset_token", "make_link", "generate_key",
    "RefreshToken", "OAuthCode", "OAuthGrant", "PersonalApiToken", "PasswordResetToken", "ApiKey",
    "TripLink", "trip_links.invite", "trip_links.join",
    "_new_link", "make_sign_in_link", "managed.create", "use_link", "open_again"}
WEB, API = "Web password", "`/api/v1/auth/login`"
OAUTH, STORED = "App or connected assistant (`/oauth/authorize`)", \
    "App refresh token, connected-app grant"
NEW, RESET = "Setup, registration, a household or managed account's link", "Password reset"
IDP, PAT, CAPTURE = "SSO, proxy header", "Personal API token", "Capture key and signed capture"
LINK = "Linked trips (SPEC-14)"             # opens one trip's copy, tested below
KEEPS = "keeps what this session had passed"      # not a way in: re-issues your own session
NOT_ONE = "signs nobody in"                       # a signed cookie of its own kind
ISSUERS = {
    "authn.issue_web_token": WEB, "authn._token": API, "authn.issue_access_token": API,
    "authn.create_refresh_token": STORED, "authn.create_reset_token": RESET,
    "authn_routes.login_submit": WEB, "authn_routes.login_form": IDP,
    "authn_routes.api_login": API, "authn_routes.api_refresh": STORED,
    "second_step_routes._open_session": WEB, "second_step_routes.sign_in": WEB,
    "second_step_routes.code_submit": WEB, "second_step_routes.password_submit": WEB,
    "second_step_routes.setup_finish": NEW,
    "second_step_routes.own_finish": KEEPS, "second_step_routes.own_remove": KEEPS,
    "second_step_routes.users_setup_link": NEW, "second_step.email_link": NEW,
    "second_step.start": NOT_ONE, "second_step.remember_browser": NOT_ONE,
    "accounts_routes.setup_submit": NEW, "accounts_routes.register_submit": NEW,
    "accounts_routes.account_set_password": KEEPS,
    "accounts_routes.forgot_submit": RESET, "accounts_routes.users_reset_link": RESET,
    "accounts_routes.account_create_token": PAT, "oauth.create_pat": PAT,
    "deletion_routes.delete_submit": KEEPS,
    "oidc_routes.oidc_callback": IDP, "oidc_routes.oidc_login": NOT_ONE,
    "confirm.grant": NOT_ONE, "confirm.confirm_sso": NOT_ONE,
    "household_routes.household_link": NOT_ONE,       # joining takes a session of your own
    "oauth_routes.authorize_page": OAUTH, "oauth_routes.authorize_decide": OAUTH,
    "oauth_routes._issue_code": OAUTH, "oauth.create_code": OAUTH,
    "oauth.exchange_code": STORED, "oauth.issue_access": STORED, "oauth._token_response": STORED,
    "capture.capture_setup_key": CAPTURE, "capture._internal_key_id": CAPTURE,
    "inbox._internal_key_id": CAPTURE, "cli.main": CAPTURE, "cli._user_cmd": NEW,
    "trip_links.invite": LINK, "trips.link_routes.invite": LINK, "api_v1.api_invite_link": LINK,
    "link_routes.join": LINK,
    "managed_accounts.create": NEW, "managed_accounts.make_sign_in_link": NEW,
    "managed_routes.account_create": NEW, "managed_routes.account_link": NEW,
    "managed_routes.sign_in_link_finish": NEW,
    "managed_accounts.open_again": NEW, "managed_routes.users_open_again": NEW,
    "accounts_routes.account_sign_out_everywhere": KEEPS,
}
_NO_ISSUER = {"Demo server"}                      # nothing in the code to walk; tested below


def _callers(names):
    found = set()

    def walk(node, module, where):
        for child in ast.iter_child_nodes(node):
            inner = where
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and where is None:
                inner = child.name
            if isinstance(child, ast.Call):
                called = getattr(child.func, "attr", None) or getattr(child.func, "id", None)
                module_of = getattr(getattr(child.func, "value", None), "id", None)
                if called in names or f"{module_of}.{called}" in names:
                    found.add(f"{module}.{where}")
            walk(child, module, inner)
    for path in sorted((ROOT / "app").rglob("*.py")):
        module = ".".join(path.relative_to(ROOT / "app").with_suffix("").parts)
        walk(ast.parse(path.read_text()), module, None)
    return found


def _rows_of_section_6():
    text = (ROOT / "SPEC-17-second-step.md").read_text()
    table = text[text.index("## 6."):text.index("## 7.")]
    rows = [line.split("|")[1].strip() for line in table.splitlines() if line.startswith("| ")]
    return set(rows) - {"Way in"}


def test_every_place_that_issues_a_credential_is_on_the_table():
    assert _callers(_PRIMITIVES) == set(ISSUERS)
    assert set(ISSUERS.values()) - {KEEPS, NOT_ONE} | _NO_ISSUER == _rows_of_section_6()


def test_every_place_that_accepts_one_asks_the_one_check():
    """`second_step.passes` is asked by each resolver, and nowhere else decides."""
    assert _callers({"passes"}) == {
        "authn.user_from_token", "authn.resolve_proxy_user", "oauth.pat_user",      # every request
        "authn.consume_refresh_token", "oauth._passes", "oauth.exchange_code",      # handing over
        "authn.refresh_needs_second_step",                                          # …and why not
        "authn_routes.api_login", "second_step_routes.sign_in",                     # starting
        "second_step_routes.password_submit"}
    # Stored credentials are looked up only in the modules that ask it.
    for model in ("RefreshToken", "OAuthGrant", "PersonalApiToken"):
        used = {p.stem for p in (ROOT / "app").rglob("*.py")
                if re.search(rf"\b{model}\b", p.read_text())}
        # `capture`, `accounts_routes` and `access_review` list and revoke your own; none
        # accepts one.
        assert used <= {"models", "authn", "oauth", "second_step", "account_purge",
                        "capture", "accounts_routes", "access_review"}, model


# --------------------------------------------------------------------------- §6: linked trips
def _hosted_trip(monkeypatch, owner):
    monkeypatch.setattr(settings, "links_host", True)
    monkeypatch.setattr(settings, "public_base_url", "https://host.example.test")
    with SessionLocal() as s:
        trip, other = Trip(name="st-shared", owner_id=owner), Trip(name="st-other", owner_id=owner)
        s.add_all([trip, other])
        s.commit()
        return trip.id, other.id


def _invitations(trip):
    with SessionLocal() as s:
        return s.query(TripLink).filter_by(trip_id=trip).count()


def _invite(c, trip, headers=None):
    """On the web, then by the API."""
    return (c.post(f"/trips/{trip}/links", data={"role": "viewer", "name": "Ben"}, headers=headers),
            c.post(f"/api/v1/trips/{trip}/links", json={"role": "viewer", "name": "Ben"},
                   headers=headers))


@pytest.mark.parametrize("how", ["half", "half as session", "old session", "held", "held token"])
def test_nobody_half_signed_in_or_held_invites_to_a_trip(how, monkeypatch, mail):
    uid = _user("st-ana")
    trip, _ = _hosted_trip(monkeypatch, uid)
    c, headers = _browser(), None
    if how.startswith("half"):
        _enrol(uid)
        _password(c, "st-ana")
        if how == "half as session":
            half = {k.name: k.value for k in c.cookies.jar}[second_step.PENDING_COOKIE]
            c = _browser()
            c.cookies.set(settings.auth_cookie_name, half)
            headers = _bearer(half)
    elif how == "old session":
        c = _signed_in(uid, mfa=False)
        _require()
    else:                               # a step that a password alone set up (§3.1)
        _enrol(uid, proven=False)
        c = _signed_in(uid, mfa=True)
        if how == "held token":
            with SessionLocal() as s:
                headers = _bearer(oauth.create_pat(s, s.get(User, uid), "st-t", mfa=True)[1])
            c = _browser()
        _require()
    web, api = _invite(c, trip, headers)
    assert web.status_code in (303, 401) and api.status_code == 401
    assert _invitations(trip) == 0


def test_a_linked_trips_secrets_sign_nobody_in(monkeypatch, mail):
    """The invitation's code and the credential it is traded for open one trip's
    copy, on /link/v1/ only."""
    uid = _user("st-ana")
    _enrol(uid)
    trip, other = _hosted_trip(monkeypatch, uid)
    _require()
    web, api = _invite(_signed_in(uid, mfa=True), trip)
    assert (web.status_code, api.status_code) == (200, 201)
    code, credential = api.json()["url"].split("#")[1], secrets.token_urlsafe(32)
    guest = _browser()
    r = guest.post("/link/v1/join", json={"code": code, "credential": credential,
                                          "server_id": "st-guest", "name": "Ben"})
    assert r.status_code == 200 and not guest.cookies
    doc = guest.get("/link/v1/trip", headers=_bearer(credential))
    assert doc.status_code == 200 and "st-shared" in doc.text
    assert "st-other" not in doc.text and other not in doc.text
    for secret in (code, credential):
        assert not _inside(_browser(), _bearer(secret))
        for name in (settings.auth_cookie_name, second_step.PENDING_COOKIE,
                     second_step.KNOWN_COOKIE):
            c = _browser()
            c.cookies.set(name, secret)
            assert not _inside(c), name
        for path in (f"/trips/{trip}", f"/api/v1/trips/{trip}", f"/api/v1/trips/{trip}/links"):
            assert _browser().get(path, headers=_bearer(secret)).status_code in (303, 401), path
        assert all(r.status_code in (303, 401) for r in _invite(_browser(), trip, _bearer(secret)))
        c = _browser()
        assert c.post("/second-step/link", data={"link": secret}).headers.get(
            "location", "/login").startswith("/login")
        assert c.post("/api/v1/auth/refresh", json={"refresh": secret}).status_code == 401
    # Nor does a person's own session or token open a link's address.
    with SessionLocal() as s:
        own = authn.issue_access_token(s.get(User, uid), mfa=True)
    assert guest.get("/link/v1/trip", headers=_bearer(own)).status_code == 401


JOIN = "/trips/join"


def _keeps(page):
    """The page keeps an invitation that comes after the "#" (static/login_keep.js)."""
    return "login_keep.js" in page.text and f'name="next" value="{JOIN}"' in page.text


def _cant_join(c, headers=None):
    return all(r.status_code in (303, 401) and r.headers.get("location", "/login").startswith("/login")
               for r in (c.get(JOIN, headers=headers),
                         c.post(JOIN, data={"invitation": "x"}, headers=headers),
                         c.post(f"{JOIN}/preview", data={"invitation": "x"}, headers=headers)))


@pytest.mark.parametrize("sso", [False, True], ids=["password", "sso"])
def test_an_invitation_survives_the_second_step(monkeypatch, mail, sso):
    """SPEC-14 §3: joining takes the whole sign-in, and the way there leads back to it."""
    monkeypatch.setattr(settings, "links_join", True)
    if sso:
        uid = _user("st-sue", auth_source="oidc", external_subject="oidc:st-sue-sub",
                    password_hash=None)
        key, _ = _enrol(uid)
        c, _ = _sso(monkeypatch, "st-sue", amr=["pwd"])
        r = _round_trip(c, f"/oidc/login?next={JOIN}")
    else:
        key, _ = _enrol(_user("st-ana"))
        c = _browser()
        r = _password(c, "st-ana", nxt=JOIN)
    assert r.headers["location"] == "/second-step?next=%2Ftrips%2Fjoin"
    assert _keeps(c.get(r.headers["location"])) and _cant_join(c)
    wrong = c.post("/second-step", data={"code": "nope", "next": JOIN})
    assert wrong.status_code == 401 and _keeps(wrong)
    r = c.post("/second-step", data={"code": _code(key), "next": JOIN})
    assert r.headers["location"] == JOIN
    assert 'id="invitation"' in c.get(JOIN).text


def test_an_invitation_survives_the_first_set_up(monkeypatch, mail):
    monkeypatch.setattr(settings, "links_join", True)
    _user("st-ana")
    _require()
    c = _browser()
    r = _password(c, "st-ana", nxt=JOIN)
    assert _keeps(c.get(r.headers["location"])) and _cant_join(c)
    r = c.post("/second-step/link", data={"link": _link_in(mail)})
    assert r.headers["location"] == "/second-step/setup?next=%2Ftrips%2Fjoin"
    page = c.post("/second-step/setup/key", data={"next": JOIN})
    assert _keeps(page) and _cant_join(c)
    done = c.post("/second-step/setup", data={"code": _code(_shown_key(page.text)), "next": JOIN})
    assert f'href="{JOIN}"' in done.text and 'id="invitation"' in c.get(JOIN).text


# --------------------------------------------------------------------------- a correct password opens nothing
@pytest.mark.parametrize("own", [False, True], ids=["required", "own second step"])
def test_a_correct_password_alone_opens_nothing(own, mail):
    uid = _user("st-ana")
    if own:
        _enrol(uid)
    else:
        _require()
    c = _browser()
    r = _password(c, "st-ana")
    assert r.status_code == 303 and r.headers["location"].startswith("/second-step")
    assert settings.auth_cookie_name not in c.cookies
    assert not _inside(c)                                   # the five-minute cookie: nothing
    half = {k.name: k.value for k in c.cookies.jar}[second_step.PENDING_COOKIE]
    assert not _inside(_browser(), _bearer(half))
    as_session = _browser()
    as_session.cookies.set(settings.auth_cookie_name, half)
    assert not _inside(as_session)

    # The apps' password sign-in, and what the server says about it.
    r = c.post("/api/v1/auth/login", json={"username": "st-ana", "password": PW})
    assert (r.status_code, r.json()["mfa_required"]) == (403, True) and "access" not in r.json()
    methods = c.get("/api/v1/auth/methods").json()
    assert (methods["password"], methods["mfa_required"]) == (own, not own)
    # A wrong password learns nothing about someone's own second step.
    r = c.post("/api/v1/auth/login", json={"username": "st-ana", "password": "wrong"})
    assert r.json().get("mfa_required") is not (own or None)

    # An app or assistant: sent to sign in, never a code.
    with SessionLocal() as s:
        client, _ = oauth.register_client(s, name="st-client", redirect_uris=[CALLBACK])
        cid = client.id
    r = c.get(_authorize(cid, "x" * 43))
    assert r.status_code == 303 and r.headers["location"].startswith("/login")

    # A password reset changes the password, and that's all.
    with SessionLocal() as s:
        reset = authn.create_reset_token(s, s.get(User, uid))
    assert c.post(f"/reset/{reset}", data={"password": "new one", "confirm": "new one"}
                  ).headers["location"] == "/login?msg=reset"
    assert not _inside(c)
    with SessionLocal() as s:
        assert second_step.enrolled(s, s.get(User, uid)) is own
    assert _password(c, "st-ana", "new one").headers["location"].startswith("/second-step")
    assert not _inside(c)


def _authorize(cid, challenge):
    return (f"/oauth/authorize?response_type=code&client_id={cid}"
            f"&redirect_uri={quote(CALLBACK, safe='')}&code_challenge={challenge}"
            "&code_challenge_method=S256&state=s&scope=yonder+offline_access")


def _credentials(uid, *, mfa):
    """One of each for `uid`, as {kind: headers or None}, plus the refresh values."""
    with SessionLocal() as s:
        user = s.get(User, uid)
        client, _ = oauth.register_client(s, name="st-client", redirect_uris=[CALLBACK])
        verifier = "v" * 50
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        code = oauth.create_code(s, client=client, user=user, redirect_uri=CALLBACK,
                                 code_challenge=challenge, scope=None, resource=None, mfa=mfa)
        late = oauth.create_code(s, client=client, user=user, redirect_uri=CALLBACK,
                                 code_challenge=challenge, scope=None, resource=None, mfa=mfa)
        out = {"access": authn.issue_access_token(user, mfa=mfa),
               "pat": oauth.create_pat(s, user, "st", mfa=mfa)[1]}
        refresh = authn.create_refresh_token(s, user, mfa=mfa)
        cid = client.id
    r = _browser().post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
        "code_verifier": verifier, "client_id": cid})
    assert r.status_code == 200, r.text
    out["oauth"] = r.json()["access_token"]
    return out, refresh, {"client_id": cid, "refresh": r.json()["refresh_token"],
                          "late": late, "verifier": verifier}


def _refresh_grant(o):
    return _browser().post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": o["refresh"], "client_id": o["client_id"]})


def test_what_began_without_one_stops_when_it_is_required_and_never_comes_back(mail):
    uid, boss = _user("st-ana"), _user("st-boss", admin=True)
    tokens, refresh, app_ = _credentials(uid, mfa=False)
    web = _signed_in(uid, mfa=False)
    assert _inside(web) and all(_inside(_browser(), _bearer(t)) for t in tokens.values())
    key, _ = _enrol(boss)
    r = _signed_in(boss, mfa=True).post("/users/security/require", data={"end_tokens": "1"})
    assert "msg=" in r.headers["location"], r.headers["location"]

    def all_shut():
        assert not _inside(web)
        for kind, token in tokens.items():
            assert not _inside(_browser(), _bearer(token)), kind
            assert _mcp(_browser(), _bearer(token)) == 401, kind
        assert _browser().post("/api/v1/auth/refresh", json={"refresh": refresh}).status_code == 401
        assert _refresh_grant(app_).status_code == 400
    all_shut()
    # The app is told why, so it can send the person to sign in again.
    assert _browser().post("/api/v1/auth/refresh",
                           json={"refresh": refresh}).json()["mfa_required"] is True
    assert _refresh_grant(app_).json()["mfa_required"] is True
    r = _browser().post("/oauth/token", data={
        "grant_type": "authorization_code", "code": app_["late"], "redirect_uri": CALLBACK,
        "code_verifier": app_["verifier"], "client_id": app_["client_id"]})
    assert r.status_code == 400 and r.json()["mfa_required"] is True
    # Turned off again: they were ended, not paused.
    with SessionLocal() as s:
        second_step.turn_off(s, s.get(User, boss))
    all_shut()
    with SessionLocal() as s:
        assert {e.action for e in s.query(AccountEvent).filter_by(actor_id=boss)} >= {
            "mfa_required_on", "mfa_required_off"}
    # Every admin is told each time; other files leave some too.
    assert [m[0] for m in mail if m[1] == "Run·dere: sign-in security changed"
            and m[0].startswith("st-")] == ["st-boss@example.test"] * 2


def test_what_began_with_one_carries_on_and_passes_it_down():
    uid = _user("st-ana")
    _enrol(uid)
    _require()
    tokens, refresh, app_ = _credentials(uid, mfa=True)
    assert all(_inside(_browser(), _bearer(t)) for t in tokens.values())
    r = _browser().post("/api/v1/auth/refresh", json={"refresh": refresh})
    assert r.status_code == 200 and _inside(_browser(), _bearer(r.json()["access"]))
    assert _browser().post("/api/v1/auth/refresh",
                           json={"refresh": r.json()["refresh"]}).status_code == 200
    r = _refresh_grant(app_)
    assert r.status_code == 200 and _inside(_browser(), _bearer(r.json()["access_token"]))


def test_a_token_that_does_not_say_is_a_no():
    """Tokens from before 5.3 have no `mfa` at all, and a string isn't a yes."""
    uid = _user("st-ana")
    _require()
    with SessionLocal() as s:
        version = s.get(User, uid).token_version
    for extra in ({}, {"mfa": "true"}, {"mfa": 1}, {"mfa": None}):
        token = authn.jwt_encode({"sub": uid, "ver": version, "typ": "web",
                                  "iat": int(time.time()), "exp": int(time.time()) + 60, **extra})
        c = _browser()
        c.cookies.set(settings.auth_cookie_name, token)
        assert not _inside(c), extra


def test_a_connected_app_gets_what_its_browser_session_had():
    uid = _user("st-ana")
    _enrol(uid)
    with SessionLocal() as s:
        cid = oauth.register_client(s, name="st-client", redirect_uris=[CALLBACK])[0].id
    page = _signed_in(uid, mfa=True).get(_authorize(cid, "x" * 43))
    req = re.search(r'name="req" value="([^"]+)"', page.text).group(1)
    r = _signed_in(uid, mfa=True).post("/oauth/authorize", data={"req": req, "decision": "allow"})
    assert parse_qs(urlparse(r.headers["location"]).query)["code"]
    with SessionLocal() as s:
        assert s.query(OAuthCode).filter_by(user_id=uid).one().mfa is True


def test_a_capture_key_adds_and_reads_nothing_back():
    uid = _user("st-ana")
    _require()
    key = generate_key()
    with SessionLocal() as s:
        s.add(ApiKey(client_name="st-key", key_hash=hash_key(key), user_id=uid))
        s.commit()
    body = json.dumps({"schema": "travel-ingest", "source": "st"}).encode()
    r = _browser().post("/ingest", content=body, headers=_bearer(key))
    assert set(r.json()) <= {"batch_id", "status", "detail", "error", "errors"}, r.json()
    assert not _inside(_browser(), _bearer(key))
    for path in ("/api/v1/trips", "/inbox", "/trips"):
        assert _browser().get(path, headers=_bearer(key)).status_code in (303, 401), path


def test_the_demo_has_no_second_step(monkeypatch):
    monkeypatch.setattr(settings, "demo_mode", True)
    monkeypatch.setattr(settings, "mfa_required", True)
    with SessionLocal() as s:
        assert second_step.required(s) is False and second_step.notice_due(s) is False
        second_step.startup(s)
    assert demo.is_closed("/second-step/setup") and demo.is_closed("/account/second-step")


# --------------------------------------------------------------------------- codes
def test_codes_match_rfc_6238():
    """Appendix B, SHA-1, eight digits."""
    key = b"12345678901234567890"
    for at, code in {59: "94287082", 1111111109: "07081804", 1111111111: "14050471",
                     1234567890: "89005924", 2000000000: "69279037",
                     20000000000: "65353130"}.items():
        assert second_step.totp(key, at // 30, digits=8) == code


def test_a_code_is_good_for_one_step_either_side():
    key, now = base64.b32encode(b"1" * 20).decode(), 1_900_000_000
    for off, good in {-60: False, -30: True, 0: True, 30: True, 60: False}.items():
        code = _code(key, now + off)
        assert (second_step._match(key, code, now) is not None) is good, off
    for bad in ("", "12345", "1234567", "１２３４５６", "12345a", "\x00" * 6):
        assert second_step._match(key, bad, now) is None


def _sign_in_code(name, code):
    c = _browser()
    _password(c, name)
    return c, c.post("/second-step", data={"code": code, "next": "/account"})


def test_signing_in_with_a_code_or_a_recovery_code_each_once(mail):
    uid = _user("st-ana")
    key, codes = _enrol(uid)
    code = _code(key)
    c, r = _sign_in_code("st-ana", f" {code[:3]} {code[3:]} ")
    assert r.headers["location"] == "/account" and _inside(c)
    assert second_step.PENDING_COOKIE not in c.cookies
    c, r = _sign_in_code("st-ana", code)
    assert r.status_code == 401 and not _inside(c)          # spent
    mail.clear()
    c, r = _sign_in_code("st-ana", codes[0].upper().replace("-", " "))
    assert r.status_code == 303 and _inside(c)
    assert mail[0][0] == "st-ana@example.test" and "recovery code" in mail[0][1]
    assert codes[0] not in mail[0][2]
    c, r = _sign_in_code("st-ana", codes[0])
    assert r.status_code == 401 and not _inside(c)
    # Someone else's codes are no use.
    _enrol(_user("st-ben"))
    c, r = _sign_in_code("st-ben", codes[1])
    assert r.status_code == 401 and not _inside(c)


def test_a_used_code_stays_used_while_the_clock_moves_on():
    key, _ = _enrol(_user("st-ana"))
    _held[0] = 1_900_000_010
    used = _code(key)
    assert _sign_in_code("st-ana", used)[1].status_code == 303
    assert _sign_in_code("st-ana", used)[1].status_code == 401
    _held[0] += 30                                          # the next code, and it still fits
    assert second_step._match(key, used) is not None
    assert _sign_in_code("st-ana", used)[1].status_code == 401
    assert _sign_in_code("st-ana", _code(key))[1].status_code == 303
    assert _sign_in_code("st-ana", used)[1].status_code == 401
    # A phone that runs ahead: the code before the one used is no good either.
    _held[0] += 60
    before = _code(key)
    assert _sign_in_code("st-ana", _code(key, _held[0] + 30))[1].status_code == 303
    assert _sign_in_code("st-ana", before)[1].status_code == 401


def test_a_household_link_is_no_way_round_the_second_step():
    from app import household_routes, households
    from app.models import Household, HouseholdInvite, HouseholdMember
    ana, ben = _user("st-ana"), _user("st-ben")
    with SessionLocal() as s:
        households.create(s, s.get(User, ana), "St home")
        code = households.make_link(s, s.get(User, ana))
    try:
        _require()
        c = _browser()
        _password(c, "st-ben")                       # half signed in
        for browser in (c, _signed_in(ben, mfa=False)):
            r = browser.post(household_routes.PAGE + "/claim", data={"code": code})
            assert r.status_code in (303, 401, 403)
            assert not r.headers.get("location", "").startswith(household_routes.PAGE)
        with SessionLocal() as s:
            assert s.get(HouseholdMember, ben) is None
            assert s.query(HouseholdInvite).filter_by(user_id=ben).count() == 0
        r = _signed_in(ben, mfa=True).post(household_routes.PAGE + "/claim",
                                           data={"code": code})
        assert r.status_code == 303
        with SessionLocal() as s:
            assert s.query(HouseholdInvite).filter_by(user_id=ben).count() == 1
    finally:
        with SessionLocal() as s:
            home = s.get(HouseholdMember, ana).household_id
            s.query(HouseholdInvite).filter_by(household_id=home).delete()
            s.query(HouseholdMember).filter_by(household_id=home).delete()
            s.query(Household).filter_by(id=home).delete()
            s.commit()


@pytest.mark.parametrize("off_site", ["https://evil.example/x", "//evil.example",
                                      "/\\evil.example", "/ok\r\nX: 1"])
def test_the_second_step_never_leads_off_the_site(off_site):
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    c = _browser()
    first = _password(c, "st-ana", nxt=off_site).headers["location"]
    assert first == "/second-step?next=%2F"
    assert "evil" not in c.get("/second-step", params={"next": off_site}).text
    r = c.post("/second-step", data={"code": _code(key), "next": off_site})
    assert r.headers["location"] == "/" and _inside(c)


@pytest.mark.parametrize("off_site", ["https://evil.example/x", "//evil.example",
                                      "/\\evil.example", "/ok\r\nX: 1"])
def test_choosing_a_password_never_leads_off_the_site(off_site, mail):
    _created(_boss())
    c = _browser()
    first = _password(c, "st-ana", FIRST, nxt=off_site).headers["location"]
    assert first == "/second-step/password?next=%2F"
    assert "evil" not in c.get("/second-step/password", params={"next": off_site}).text
    r = c.post("/second-step/password", data={"password": "only mine 1", "confirm": "only mine 1",
                                              "next": off_site})
    assert r.headers["location"] == "/" and _inside(c)


@pytest.mark.parametrize("kind", ["code", "recovery"])
def test_two_requests_with_one_code_let_one_in(kind, monkeypatch):
    uid = _user("st-ana")
    key, codes = _enrol(uid)
    code = _code(key) if kind == "code" else codes[0]
    gate, real, got = threading.Barrier(2), second_step._row, []

    def both_have_read(session, user):
        row = real(session, user)
        gate.wait(10)                       # neither has spent it yet
        return row
    monkeypatch.setattr(second_step, "_row", both_have_read)

    def go():
        with SessionLocal() as s:
            got.append(second_step.verify(s, s.get(User, uid), code))
    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert sorted(got) == [False, True]


def test_wrong_codes_and_wrong_passwords_are_counted_apart():
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    c = _browser()
    _password(c, "st-ana")
    for _ in range(settings.login_rate_limit + 1):            # a stranger, no password
        last = _password(_browser(), "st-ana", "wrong")
    assert last.status_code == 429
    assert c.post("/second-step", data={"code": _code(key)}).status_code == 303 and _inside(c)
    # A right one isn't counted: signing in often doesn't lock anyone out.
    _forget_tries()
    for _ in range(settings.login_rate_limit + 2):
        _renew(uid)
        c, r = _sign_in_code("st-ana", _code(key))
        assert r.status_code == 303


def test_the_half_signed_in_cookie_ends_with_a_password_change_and_in_time():
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    c = _browser()
    _password(c, "st-ana")
    with SessionLocal() as s:
        authn.end_sessions(s, s.get(User, uid))
        s.commit()
    r = c.post("/second-step", data={"code": _code(key)})
    assert r.headers["location"].startswith("/login") and not _inside(c)
    claims = authn.jwt_decode(dict(_half(c, "st-ana"))[second_step.PENDING_COOKIE])
    assert claims["exp"] - claims["iat"] == 300


def _half(c, name):
    _password(c, name)
    return [(k.name, k.value) for k in c.cookies.jar]


# --------------------------------------------------------------------------- setting it up
def test_a_password_alone_cannot_set_it_up(mail):
    uid = _user("st-ana")
    _require()
    thief = _browser()
    assert _password(thief, "st-ana").headers["location"].startswith("/second-step/setup")
    assert len(mail) == 1 and mail[0][0] == "st-ana@example.test"
    page = thief.get("/second-step/setup")
    assert page.headers["cache-control"] == "no-store" and "emailed you a link" in page.text
    assert thief.post("/second-step/setup/key").status_code == 403
    assert thief.post("/second-step/setup", data={"code": "123456"}).status_code == 403
    with SessionLocal() as s:                                # nothing was even made
        assert s.query(UserMfa).filter_by(user_id=uid).one().pending_enc is None
    # A link for another account doesn't open this one.
    _user("st-ben")
    _password(_browser(), "st-ben")
    thief.post("/second-step/link", data={"link": _link_in(mail)})
    assert thief.post("/second-step/setup/key").status_code == 403


def test_the_emailed_link_and_the_password_set_it_up_once(mail):
    uid = _user("st-ana")
    _require()
    c = _browser()
    _password(c, "st-ana", nxt="/trips")
    link = _link_in(mail)
    assert "?" not in link and f"/{link}" not in mail[0][2]     # never in a path or a query
    # The link alone, without the password, signs nobody in and sets nothing up.
    other = _browser()
    assert other.post("/second-step/link", data={"link": link}).headers["location"] == "/login"
    assert other.post("/second-step/setup/key").headers["location"].startswith("/login")
    assert not _inside(other)

    assert c.post("/second-step/link",
                  data={"link": f"https://trips.example.test/second-step/link#{link}"}
                  ).headers["location"] == "/second-step/setup?next=%2Ftrips"
    page = c.post("/second-step/setup/key", data={"next": "/trips"})
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    assert "<svg" in page.text and "http" not in re.search(r"<svg.*?</svg>", page.text, re.S
                                                           ).group(0).replace("http://www.w3.org", "")
    key = _shown_key(page.text)
    assert key not in c.get("/second-step/setup").text            # shown once
    wrong = "000000" if _code(key) != "000000" else "111111"
    assert c.post("/second-step/setup", data={"code": wrong}).status_code == 400
    assert not _inside(c)
    done = c.post("/second-step/setup", data={"code": _code(key), "next": "/trips"})
    assert done.status_code == 200 and done.headers["cache-control"] == "no-store"
    codes = re.findall(r"\b(?:[a-z2-7]{4}-){3}[a-z2-7]{4}\b", done.text)
    assert len(codes) == 10 and 'href="/trips"' in done.text and _inside(c)
    # The link is spent, and so is the code that proved the app holds the key.
    assert other.post("/second-step/link", data={"link": link}).status_code == 400
    late, r = _sign_in_code("st-ana", _code(key))
    assert r.status_code == 401
    with SessionLocal() as s:
        row = s.query(UserMfa).filter_by(user_id=uid).one()
        stored = " ".join(str(v) for v in vars(row).values()) + " ".join(
            h.code_hash for h in s.query(MfaRecoveryCode).filter_by(user_id=uid)) + " ".join(
            f"{e.action}{e.detail}" for e in s.query(AccountEvent).filter_by(user_id=uid))
        assert key not in stored and link not in stored and not any(x in stored for x in codes)
    assert "second step was set up" in mail[-1][1] and key not in mail[-1][2]


def test_an_expired_link_and_a_stale_form(mail):
    uid = _user("st-ana")
    _require()
    c = _browser()
    _password(c, "st-ana")
    link = _link_in(mail)
    c.post("/second-step/link", data={"link": link})
    key = _shown_key(c.post("/second-step/setup/key").text)
    with SessionLocal() as s:
        s.query(UserMfa).filter_by(user_id=uid).update(
            {"link_expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
        s.commit()
    assert c.post("/second-step/setup", data={"code": _code(key)}).status_code == 403
    assert not _inside(c)
    for junk in ("", "x", "#", "../../x", "a" * 5000):
        assert c.post("/second-step/link", data={"link": junk}).status_code in (400, 422), junk


def test_setup_emails_are_few_and_never_built_from_the_request(mail, monkeypatch):
    _user("st-ana")
    _require()
    c = _browser()
    c.post("/login", data={"username": "st-ana", "password": PW}, headers={"Host": "evil.test"})
    assert "evil.test" not in mail[0][2]
    _password(c, "st-ana")                                   # signing in again: the same link
    assert len(mail) == 1
    for _ in range(6):
        c.post("/second-step/setup/link")
    assert len(mail) == 3
    monkeypatch.setattr(settings, "public_base_url", "https://trips.example.test")
    second_step._links._hits.clear()
    c.post("/second-step/setup/link")
    assert "https://trips.example.test/second-step/link#" in mail[-1][2]


def test_someone_no_email_reaches_gets_the_link_from_an_admin(mail, caplog):
    uid, boss = _user("st-ana", email=None), _user("st-boss", admin=True)
    _enrol(boss)
    _require()
    c = _browser()
    _password(c, "st-ana")
    assert "Ask an admin" in c.get("/second-step/setup").text
    admin = _signed_in(boss, mfa=True)
    page = admin.post(f"/users/{uid}/second-step/link")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    link = re.search(r"/second-step/link#([\w-]+)", page.text).group(1)
    c.post("/second-step/link", data={"link": link})
    key = _shown_key(c.post("/second-step/setup/key").text)
    assert c.post("/second-step/setup", data={"code": _code(key)}).status_code == 200
    assert _inside(c)
    assert link not in caplog.text
    # Not for someone email does reach, and not by anyone but an admin.
    ben = _user("st-ben")
    assert "err=" in admin.post(f"/users/{ben}/second-step/link").headers["location"]
    assert c.post(f"/users/{ben}/second-step/link").status_code == 403


def test_a_new_account_sets_it_up_as_part_of_being_created(monkeypatch, mail):
    monkeypatch.setattr(settings, "auth_registration_open", True)
    _require()
    c = _browser()
    r = c.post("/register", data={"username": "st-new", "password": PW,
                                  "email": "new@example.test"})
    assert r.headers["location"].startswith("/second-step/setup") and not _inside(c)
    key = _shown_key(c.post("/second-step/setup/key").text)          # no link needed
    assert c.post("/second-step/setup", data={"code": _code(key)}).status_code == 200
    assert _inside(c)
    # Left halfway, the account waits for the link like any other.
    c = _browser()
    c.post("/register", data={"username": "st-new2", "password": PW, "email": "n2@example.test"})
    again = _browser()
    _password(again, "st-new2")
    assert again.post("/second-step/setup/key").status_code == 403


def test_naming_who_looks_after_them_is_no_way_past_it(monkeypatch, mail):
    """Signing up with a household's manager (SPEC-16 §6) opens nothing by itself."""
    monkeypatch.setattr(settings, "auth_registration_open", True)
    _user("st-ana")
    _require()
    for name in ("Mia", ""):
        c = _browser()
        r = c.post("/register", data={"username": f"st-kid{name}", "password": PW,
                                      "email": f"kid{name}@example.test", "new_traveler": name,
                                      "household_manager": "st-ana"})
        assert r.headers["location"].startswith("/second-step/setup") and not _inside(c), name


def test_setup_asks_everyone_only_once_the_admins_own_works(monkeypatch):
    monkeypatch.setattr(authn, "user_count", lambda session: 0)
    c = _browser()
    assert re.search(r'name="second_step" value="1" checked', c.get("/setup").text)
    r = c.post("/setup", data={"username": "st-first", "password": PW,
                               "email": "first@example.test", "second_step": "1"})
    assert r.headers["location"].startswith("/second-step/setup")
    with SessionLocal() as s:
        assert second_step.required(s) is False
    key = _shown_key(c.post("/second-step/setup/key").text)
    assert c.post("/second-step/setup", data={"code": _code(key)}).status_code == 200
    with SessionLocal() as s:
        assert second_step.required(s) is True
    assert _inside(c)
    # Unticked: straight in, and not asked again.
    _wipe()
    c = _browser()
    r = c.post("/setup", data={"username": "st-first", "password": PW,
                               "email": "first@example.test"})
    assert r.headers["location"] == "/" and _inside(c)
    with SessionLocal() as s:
        assert second_step.required(s) is False and second_step.notice_due(s) is False


# --------------------------------------------------------------------------- requiring it
def test_who_can_require_it_and_stop(monkeypatch, mail):
    boss, ana = _user("st-boss", admin=True), _user("st-ana")
    without = _signed_in(boss, mfa=False)
    assert "err=Set+up+your+own" in without.post("/users/security/require").headers["location"]
    key, _ = _enrol(boss)
    assert _signed_in(ana, mfa=False).post("/users/security/require").status_code == 403
    monkeypatch.setattr(settings, "secrets_keys", "")
    monkeypatch.setattr(settings, "secrets_key", "")
    monkeypatch.setattr(settings, "secrets_key_file", "")
    admin = _signed_in(boss, mfa=True)
    assert "err=" in admin.post("/users/security/require").headers["location"]
    monkeypatch.setattr(settings, "secrets_keys", f"v1:{KEY1}")
    assert "msg=" in admin.post("/users/security/require").headers["location"]
    # Stopping takes a code, not just the session.
    r = admin.post("/users/security/stop")
    assert r.headers["location"].startswith("/account/confirm")
    assert admin.post("/account/confirm", data={"password": PW}).status_code == 400
    with SessionLocal() as s:
        assert second_step.required(s)
    confirmed = _confirmed(boss, "st-boss", key)
    monkeypatch.setattr(settings, "mfa_required", True)
    assert "err=" in confirmed.post("/users/security/stop").headers["location"]
    monkeypatch.setattr(settings, "mfa_required", False)
    assert "msg=" in confirmed.post("/users/security/stop").headers["location"]
    with SessionLocal() as s:
        assert not second_step.required(s)


def test_kept_api_tokens_are_only_the_ones_there_at_the_time():
    boss, ana = _user("st-boss", admin=True), _user("st-ana")
    _enrol(boss)
    with SessionLocal() as s:
        kept = oauth.create_pat(s, s.get(User, ana), "st-old")[1]
    admin = _signed_in(boss, mfa=True)
    page = admin.get("/users").text
    box = re.search(r'<input[^>]*name="keep_tokens"[^>]*>\s*<span>(.*?)</span>', page, re.S)
    assert "checked" not in box.group(0) and "st-ana" in box.group(1) and kept not in page
    admin.post("/users/security/require", data={"keep_tokens": "1"})
    assert _inside(_browser(), _bearer(kept))
    with SessionLocal() as s:
        later = oauth.create_pat(s, s.get(User, ana), "st-later")[1]
    assert not _inside(_browser(), _bearer(later))
    # A kept token can't make a token: that takes a browser that passed.
    r = _browser().post("/account/tokens", data={"name": "st-x"}, headers=_bearer(kept))
    assert r.status_code == 403
    # It outlives its owner setting up their second step, but not the admin's change of mind.
    _enrol(ana)
    assert _inside(_browser(), _bearer(kept))
    admin.post("/users/security/revoke-tokens")
    assert not _inside(_browser(), _bearer(kept))


def test_the_environment_setting(monkeypatch, mail):
    uid = _user("st-ana")
    with SessionLocal() as s:                                  # an earlier run's
        s.query(AccountEvent).filter_by(detail="TX_MFA_REQUIRED").delete()
        s.commit()
    tokens, refresh, _ = _credentials(uid, mfa=False)
    monkeypatch.setattr(settings, "mfa_required", True)
    monkeypatch.setattr(settings, "secrets_keys", "")
    with SessionLocal() as s:
        with pytest.raises(second_step.Misconfigured):
            second_step.startup(s)
    monkeypatch.setattr(settings, "secrets_keys", f"v1:{KEY1}")
    with SessionLocal() as s:
        second_step.startup(s)
        second_step.startup(s)                                 # a restart changes nothing more
        assert s.query(AccountEvent).filter_by(action="mfa_required_on",
                                               detail="TX_MFA_REQUIRED").count() == 1
        s.query(AccountEvent).filter_by(detail="TX_MFA_REQUIRED").delete()
        s.commit()
    monkeypatch.setattr(settings, "mfa_required", False)
    with SessionLocal() as s:
        second_step.startup(s)
        s.query(AccountEvent).filter_by(detail="TX_MFA_REQUIRED").delete()
        s.commit()
    assert not any(_inside(_browser(), _bearer(t)) for t in tokens.values())
    assert _browser().post("/api/v1/auth/refresh", json={"refresh": refresh}).status_code == 401


def test_an_upgraded_server_tells_admins_until_one_answers():
    boss, ana = _user("st-boss", admin=True), _user("st-ana")
    text = "You can now require a second step"
    admin = _signed_in(boss, mfa=False)
    assert text in admin.get("/account").text
    assert text not in _signed_in(ana, mfa=False).get("/account").text
    assert _signed_in(ana, mfa=False).post("/users/security/dismiss").status_code == 403
    admin.post("/users/security/dismiss")
    assert text not in admin.get("/account").text


# --------------------------------------------------------------------------- your own
def test_turning_your_own_on_and_off(mail):
    uid = _user("st-ana")
    c = _signed_in(uid, mfa=False)
    other = _signed_in(uid, mfa=False)
    for path in ("", "/key", "/codes", "/remove", "/link"):       # each needs a fresh confirmation
        r = c.post(f"/account/second-step{path}")
        assert r.headers["location"].startswith("/account/confirm"), path
    c = _confirmed(uid, "st-ana")
    assert c.post("/account/second-step/key").status_code == 403  # the emailed link first
    c.post("/account/second-step/link")
    assert c.post("/second-step/link", data={"link": _link_in(mail)}
                  ).headers["location"] == "/account/second-step"
    key = _shown_key(c.post("/account/second-step/key").text)
    assert c.post("/account/second-step", data={"code": _code(key)}).status_code == 200
    assert _inside(c) and not _inside(other)                      # every other session ended
    # Replacing it leaves the old one working until the new one is proven.
    _renew(uid)
    c = _confirmed(uid, "st-ana", key)
    new = _shown_key(c.post("/account/second-step/key").text)
    assert _sign_in_code("st-ana", _code(key))[1].status_code == 303
    assert c.post("/account/second-step", data={"code": _code(new)}).status_code == 200
    _renew(uid)
    assert _sign_in_code("st-ana", _code(key))[1].status_code == 401
    # Off again; not while the server requires it.
    c = _confirmed(uid, "st-ana", new)
    _require()
    assert c.post("/account/second-step/remove").status_code == 400
    with SessionLocal() as s:
        second_step._put(s, second_step._REQUIRED, "0")
        s.commit()
    assert c.post("/account/second-step/remove").headers["location"].startswith("/account?msg")
    assert _password(_browser(), "st-ana").headers["location"] == "/account"
    assert "removed" in mail[-1][1]


def test_setting_one_up_never_replaces_one_unless_that_was_asked():
    """Two set-ups at once: the first to finish wins, the other changes nothing."""
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    with SessionLocal() as s:
        user = s.get(User, uid)
        other = second_step.begin(s, user)["key"].replace(" ", "")
        assert second_step.finish(s, user, _code(other), replacing=False) is None
        assert second_step.verify(s, user, _code(key)) is True


def test_new_recovery_codes_replace_the_old():
    uid = _user("st-ana")
    key, old = _enrol(uid)
    page = _confirmed(uid, "st-ana", key).post("/account/second-step/codes",
                                               data={"code": _code(key)})
    _renew(uid)
    new = re.findall(r"\b(?:[a-z2-7]{4}-){3}[a-z2-7]{4}\b", page.text)
    assert page.headers["cache-control"] == "no-store" and len(new) == 10
    assert _sign_in_code("st-ana", old[0])[1].status_code == 401
    assert _sign_in_code("st-ana", new[0])[1].status_code == 303


def test_changing_the_password_or_email_takes_a_code_too():
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    c = _signed_in(uid, mfa=True)

    def go(path, **data):
        return c.post(path, data=data).headers["location"]
    new = {"password": "next", "confirm": "next"}
    # The answer doesn't say which of the two was wrong.
    bad = {go("/account/password", current_password=PW, **new),
           go("/account/password", current_password="no", code=_code(key), **new)}
    assert len(bad) == 1 and "err=" in bad.pop()
    assert "err=" in go("/account/email", current_password=PW, email="x@example.test")
    r = c.put("/api/v1/auth/me/email", json={"email": "x@example.test", "current_password": PW})
    assert r.status_code == 403
    _renew(uid)
    r = c.put("/api/v1/auth/me/email", json={"email": "x@example.test", "current_password": PW,
                                             "code": _code(key)})
    assert r.status_code == 200
    _renew(uid)
    assert "msg=" in go("/account/password", current_password=PW, code=_code(key), **new)
    assert _inside(c)                                    # this browser stays, having passed


def test_an_admins_own_row_on_users_takes_a_code_too():
    boss = _user("st-boss", admin=True)
    key, _ = _enrol(boss)
    c = _signed_in(boss, mfa=True)
    for path, data in (("password", {"password": "x"}), ("email", {"email": "x@example.test"}),
                       ("reset-link", {})):
        r = c.post(f"/users/{boss}/{path}", data=data)
        assert r.headers["location"].startswith("/account/confirm"), path
    c = _confirmed(boss, "st-boss", key)
    assert "link=" in c.post(f"/users/{boss}/reset-link").headers["location"]


# --------------------------------------------------------------------------- a lost phone
def test_an_admin_clears_one_and_still_cannot_get_in(mail):
    uid, boss = _user("st-ana"), _user("st-boss", admin=True)
    _enrol(uid)
    key, _ = _enrol(boss)
    _require()
    ana = _signed_in(uid, mfa=True)
    url = f"/users/{uid}/second-step/clear"
    assert ana.post(f"/users/{boss}/second-step/clear").status_code == 403
    assert _signed_in(boss, mfa=True).post(url).headers["location"].startswith("/account/confirm")
    assert _inside(ana)
    mail.clear()
    admin = _confirmed(boss, "st-boss", key)
    assert admin.post(f"/users/{boss}/second-step/clear").status_code == 400     # not their own
    assert admin.post("/users/nobody/second-step/clear").status_code == 404
    assert "msg=" in admin.post(url).headers["location"]
    assert not _inside(ana)
    assert mail[0][0] == "st-ana@example.test" and "removed" in mail[0][1]
    with SessionLocal() as s:
        assert s.query(AccountEvent).filter_by(user_id=uid, action="mfa_cleared",
                                               actor_id=boss).count() == 1
        assert s.query(MfaRecoveryCode).filter_by(user_id=uid).count() == 0
    # The admin has no password for it, and no link: that goes to the person.
    assert "err=" in admin.post(f"/users/{uid}/second-step/link").headers["location"]
    assert "err=" in admin.post(f"/users/{uid}/password", data={"password": "x"}
                                ).headers["location"]
    c = _browser()
    assert _password(c, "st-ana").headers["location"].startswith("/second-step/setup")
    assert c.post("/second-step/setup/key").status_code == 403


def test_the_last_admin_uses_the_command_line(capsys):
    from app import cli
    boss = _user("st-boss", admin=True)
    _enrol(boss)
    _require()
    assert cli.main(["mfa-clear", "st-boss"]) == 0
    link = re.search(r"/second-step/link#([\w-]+)", capsys.readouterr().out).group(1)
    c = _browser()
    _password(c, "st-boss")
    c.post("/second-step/link", data={"link": link})
    key = _shown_key(c.post("/second-step/setup/key").text)
    assert c.post("/second-step/setup", data={"code": _code(key)}).status_code == 200


# --------------------------------------------------------------------------- identity providers
def _sso(monkeypatch, name, **claims):
    """A round trip through a stand-in provider, for a fresh browser."""
    monkeypatch.setattr(settings, "oidc_enabled", True)
    monkeypatch.setattr(settings, "oidc_issuer", "https://idp.test")
    monkeypatch.setattr(settings, "oidc_client_id", "st")
    monkeypatch.setattr(oidc, "discovery", lambda: {
        "issuer": "https://idp.test", "authorization_endpoint": "https://idp.test/authorize",
        "token_endpoint": "https://idp.test/token"})
    monkeypatch.setattr(oidc, "exchange_code", lambda code, uri, verifier: {"id_token": "h.p.s"})
    monkeypatch.setattr(oidc, "decode_id_token", lambda t: {
        "sub": f"{name}-sub", "preferred_username": name, **claims})
    monkeypatch.setattr(oidc, "validate_claims", lambda claims, nonce: None)
    c = _browser()
    return c, _round_trip(c, "/oidc/login?next=/account")


def _round_trip(c, start):
    r = c.get(start)
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    return c.get(f"/oidc/callback?code=x&state={state}")


@pytest.mark.parametrize("amr,enough", [
    (["mfa"], True), (["pwd", "otp"], True), (["pwd", "hwk"], True), (["pwd", "sc"], True),
    (None, False), ([], False), (["pwd"], False), (["otp"], False), (["pwd", "sms"], False),
    (["pwd", "mca"], False), (["pwd", "geo"], False), (["pwd", "2fa"], False),
    ("mfa", False), ("pwd otp", False), ({"mfa": True}, False), ([["mfa"], 1], False),
    (["MFA"], False)])
def test_which_amr_values_count(amr, enough):
    assert second_step.provider_used_one({"amr": amr} if amr is not None else {}) is enough


def test_an_sso_sign_in_is_asked_for_a_code_unless_the_provider_did(monkeypatch):
    _user("st-ana", auth_source="oidc", password_hash=None, external_subject="oidc:st-ana-sub")
    _require()
    c, r = _sso(monkeypatch, "st-ana")
    assert r.headers["location"].startswith("/second-step/setup") and not _inside(c)
    c, r = _sso(monkeypatch, "st-ana", amr=["pwd", "otp"])
    assert r.headers["location"] == "/account" and _inside(c)
    monkeypatch.setattr(settings, "oidc_mfa_trusted", True)
    c, r = _sso(monkeypatch, "st-ana")
    assert _inside(c)


def test_confirming_with_sso_takes_the_providers_second_step_or_a_code(monkeypatch):
    uid = _user("st-ana", auth_source="oidc", password_hash=None,
                external_subject="oidc:st-ana-sub")
    key, _ = _enrol(uid)
    c, _ = _sso(monkeypatch, "st-ana")
    assert c.post("/second-step", data={"code": _code(key)}).status_code == 303
    _renew(uid)
    me = "/account/confirm"
    assert c.post(me, data={"code": _code(key)}).status_code == 400       # a code alone: no
    assert _round_trip(c, f"{me}/sso").headers["location"].startswith(me)
    assert c.post("/account/second-step/codes").headers["location"].startswith(me)
    assert c.post(me, data={"code": "000000x"}).status_code == 400
    assert c.post(me, data={"code": _code(key)}).headers["location"] == "/account"
    _renew(uid)
    assert c.post("/account/second-step/codes", data={"code": _code(key)}).status_code == 200
    # …or the provider's own, when its token shows one.
    c, _ = _sso(monkeypatch, "st-ana", amr=["mfa"])
    assert _round_trip(c, f"{me}/sso").headers["location"] == "/account"


def test_the_proxy_header_is_only_the_first_step(monkeypatch):
    monkeypatch.setattr(settings, "auth_proxy_header_trust", True)
    uid = _user("st-ana", auth_source="proxy", password_hash=None, external_subject="proxy:st-ana")
    header = {settings.auth_proxy_header: "st-ana"}
    assert _inside(_browser(), header)
    key, _ = _enrol(uid)
    c = _browser()
    assert not _inside(c, header)
    assert c.get("/login?next=/account", headers=header).headers["location"].startswith(
        "/second-step?")
    assert c.post("/second-step", data={"code": _code(key)}, headers=header).status_code == 303
    assert _inside(c, header)
    # A name nobody has: no account is made by a request that only knocks.
    _require()
    stranger = {settings.auth_proxy_header: "st-new"}
    assert not _inside(_browser(), stranger)
    with SessionLocal() as s:
        assert s.query(User).filter_by(username="st-new").count() == 0
    monkeypatch.setattr(settings, "auth_proxy_mfa_trusted", True)
    assert _inside(_browser(), header)


def test_an_account_that_moved_to_sso_loses_its_password_at_that_sign_in(monkeypatch, mail):
    uid, boss = _user("st-ana", external_subject="oidc:st-ana-sub"), _user("st-boss", admin=True)
    # Adopted before 5.3: the password works until the next SSO sign-in (§5).
    assert _password(_browser(), "st-ana").headers["location"] == "/account"
    with SessionLocal() as s:
        reset = authn.create_reset_token(s, s.get(User, uid))
    _, r = _sso(monkeypatch, "st-ana")
    assert r.headers["location"] == "/account"
    assert _password(_browser(), "st-ana").status_code == 401
    login = {"username": "st-ana", "password": PW}
    assert _browser().post("/api/v1/auth/login", json=login).status_code == 401
    _browser().post(f"/reset/{reset}", data={"password": "x", "confirm": "x"})     # nor by reset
    assert _password(_browser(), "st-ana", "x").status_code == 401
    # An admin turns it back on, and the next SSO sign-in leaves it on.
    url = f"/users/{uid}/password-sign-in"
    assert _signed_in(boss, mfa=False).post(url).headers["location"].startswith("/account/confirm")
    admin = _confirmed(boss, "st-boss")
    assert "msg=" in admin.post(url).headers["location"]
    assert _password(_browser(), "st-ana").status_code == 303
    _sso(monkeypatch, "st-ana")
    assert _password(_browser(), "st-ana").status_code == 303
    assert "msg=" in admin.post(url).headers["location"]                           # and off again
    assert _password(_browser(), "st-ana").status_code == 401
    # The operator's way back when the provider is gone and nobody can sign in.
    from app import cli
    assert cli.main(["set-password", "st-ana", "--password", "from the server"]) == 0
    assert _password(_browser(), "st-ana", "from the server").status_code == 303


# --------------------------------------------------------------------------- the stored key
def test_the_key_is_bound_to_its_person_and_rotates(monkeypatch):
    with SessionLocal() as s:                      # made-up ciphertext other tests left
        s.query(UserMfa).delete()
        s.commit()
    ana, ben = _user("st-ana"), _user("st-ben")
    key, _ = _enrol(ana)
    _enrol(ben)
    with SessionLocal() as s:
        rows = {r.user_id: r for r in s.query(UserMfa).filter(UserMfa.user_id.in_([ana, ben]))}
        rows[ben].secret_enc = rows[ana].secret_enc            # moved in the database
        s.commit()
        assert second_step.verify(s, s.get(User, ben), _code(key)) is False
        s.query(UserMfa).filter_by(user_id=ben).delete()
        s.commit()
    monkeypatch.setattr(settings, "secrets_keys", f"v2:{KEY2},v1:{KEY1}")
    with SessionLocal() as s:
        assert second_step.rotate(s) >= 1
        s.commit()
        assert secretbox.key_id(s.query(UserMfa).filter_by(user_id=ana).one().secret_enc) == "v2"
    monkeypatch.setattr(settings, "secrets_keys", f"v2:{KEY2}")
    with SessionLocal() as s:
        assert second_step.verify(s, s.get(User, ana), _code(key)) is True


# --------------------------------------------------------------------------- §3.1: a password thief who prepares
def _events(uid):
    with SessionLocal() as s:
        return [(e.action, e.detail) for e in s.query(AccountEvent).filter_by(user_id=uid)
                .order_by(AccountEvent.at)]


def _boss():
    """An admin's browser, signed in and freshly confirmed with a code."""
    boss = _user("st-boss", admin=True)
    key, _ = _enrol(boss)
    return _confirmed(boss, "st-boss", key)


def _change_email(c, address, api=False):
    if api:
        return c.put("/api/v1/auth/me/email", json={"email": address, "current_password": PW})
    return c.post("/account/email", data={"email": address, "current_password": PW})


@pytest.mark.parametrize("api", [False, True], ids=["web", "api"])
def test_an_email_change_tells_the_old_address(api, mail):
    uid = _user("st-ana")
    _change_email(_signed_in(uid, mfa=False), "thief@evil.example", api)
    [(to, subject, body)] = mail
    assert to == "st-ana@example.test" and "changed" in subject
    assert "thief" not in body and "evil" not in body
    assert ("email_changed", "t…@e….example") in _events(uid)
    # …and the account page says so, for someone no email reaches.
    assert "email address changed to t…@e….example" in _signed_in(uid, mfa=False).get("/account").text


def test_a_changed_address_gets_no_setup_link_until_an_admin_says_so(mail):
    uid = _user("st-ana")
    admin = _boss()
    thief = _signed_in(uid, mfa=False)
    assert "err=" not in _change_email(thief, "thief@evil.example").headers["location"]
    mail.clear()
    before = admin.get("/users").text                          # listed before it is turned on
    assert "This is them" in before and "thief@evil.example" in before
    admin.post("/users/security/require", data={"end_tokens": "1"})
    assert "This is them" in admin.get("/users").text          # and after
    mail.clear()
    c = _browser()
    _password(c, "st-ana")
    page = c.get("/second-step/setup").text
    assert "Ask an admin of this" in page
    c.post("/second-step/setup/link")
    admin.post("/users/security/remind")
    assert not [m for m in mail if m[0] == "thief@evil.example"]
    # "This is them": the link goes out again.
    assert "Confirmed" in admin.post(f"/users/{uid}/second-step/confirm").headers["location"]
    _password(c, "st-ana")
    assert mail[-1][0] == "thief@evil.example" and "Set up your second step" in mail[-1][1]


def test_a_link_sent_before_it_was_required_does_not_get_the_thief_in(mail):
    """The link was made while it still could be; it stops when one is required."""
    uid = _user("st-ana")
    thief = _signed_in(uid, mfa=False)
    _change_email(thief, "thief@evil.example")
    thief.post("/account/confirm", data={"next": "/account/second-step", "password": PW})
    thief.post("/account/second-step/link")
    link = _link_in(mail)
    _require()
    c = _browser()
    _password(c, "st-ana")
    assert c.post("/second-step/link", data={"link": link}).status_code == 400
    assert c.post("/second-step/setup/key").status_code == 403


def test_the_admin_can_hand_a_link_to_someone_whose_address_is_doubted(mail):
    uid = _user("st-ana")
    admin = _boss()
    _change_email(_signed_in(uid, mfa=False), "new@example.test")
    admin.post("/users/security/require", data={"end_tokens": "1"})
    page = admin.post(f"/users/{uid}/second-step/link")
    link = re.search(r"/second-step/link#([\w-]+)", page.text).group(1)
    c = _browser()
    _password(c, "st-ana")
    c.post("/second-step/link", data={"link": link})
    key = _shown_key(c.post("/second-step/setup/key").text)
    assert c.post("/second-step/setup", data={"code": _code(key)}).status_code == 200
    assert _inside(c)


def test_the_doubt_ends_after_90_days_and_never_starts_for_a_proven_change(mail):
    uid = _user("st-ana")
    _change_email(_signed_in(uid, mfa=False), "new@example.test")
    with SessionLocal() as s:
        user = s.get(User, uid)
        assert second_step.doubt(s, user) == "email"
        user.email_unproven_at = datetime.now(timezone.utc) - timedelta(days=91)
        assert second_step.doubt(s, user) == ""
        s.rollback()
    key, _ = _enrol(uid)
    c = _signed_in(uid, mfa=True)
    c.post("/account/email", data={"email": "newer@example.test", "current_password": PW,
                                   "code": _code(key)})
    with SessionLocal() as s:
        assert s.get(User, uid).email_unproven_at is None


def _own_set_up(c, mail):
    """Set up one's own second step from the Account page; returns its key."""
    c.post("/account/confirm", data={"next": "/account/second-step", "password": PW})
    if "/account/second-step/link" in c.get("/account/second-step").text:
        c.post("/account/second-step/link")
        c.post("/second-step/link", data={"link": _link_in(mail)})
    key = _shown_key(c.post("/account/second-step/key").text)
    assert c.post("/account/second-step", data={"code": _code(key)}).status_code == 200
    return key


@pytest.mark.parametrize("smtp", [False, True], ids=["no email", "changed address"])
def test_a_step_set_up_with_only_a_password_does_not_count_once_required(smtp, mail, monkeypatch):
    uid = _user("st-ana")
    admin = _boss()
    if not smtp:
        monkeypatch.setattr(settings, "smtp_host", "")
    thief = _signed_in(uid, mfa=False)
    if smtp:
        _change_email(thief, "thief@evil.example")
    key = _own_set_up(thief, mail)
    _renew(uid)
    if smtp:                                 # a change it "passes" itself proves nothing either
        thief.post("/account/email", data={"email": "thief2@evil.example",
                                           "current_password": PW, "code": _code(key)})
        with SessionLocal() as s:
            assert s.get(User, uid).email_unproven_at is not None
        _renew(uid)
    token = re.search(r"ypat_[\w-]+", thief.post("/account/tokens", data={"name": "x"}).text).group(0)
    assert _inside(thief) and _inside(_browser(), _bearer(token))
    assert "set up with only a password" in admin.get("/users").text
    admin.post("/users/security/require", data={"keep_tokens": "1"})
    assert not _inside(thief) and not _inside(_browser(), _bearer(token))
    c, r = _sign_in_code("st-ana", _code(key))
    assert r.status_code == 403 and "admin has to confirm" in r.text and not _inside(c)
    # The way back for the real person: an admin's word.
    admin.post(f"/users/{uid}/second-step/confirm")
    c, r = _sign_in_code("st-ana", _code(key))
    assert r.status_code == 303 and _inside(c)


@pytest.mark.parametrize("smtp", [False, True], ids=["no email", "changed address"])
def test_removing_an_unproven_step_proves_nothing_either(smtp, mail, monkeypatch):
    uid = _user("st-ana")
    if not smtp:
        monkeypatch.setattr(settings, "smtp_host", "")
    thief = _signed_in(uid, mfa=False)
    if smtp:
        _change_email(thief, "thief@evil.example")
    key = _own_set_up(thief, mail)
    _renew(uid)
    thief.post("/account/confirm", data={"next": "/account/second-step", "password": PW,
                                         "code": _code(key)})
    assert "removed" in thief.post("/account/second-step/remove").headers["location"]
    assert _inside(thief)
    if smtp:
        _change_email(thief, "thief2@evil.example")
    else:
        _own_set_up(thief, mail)
    with SessionLocal() as s:
        assert second_step.doubt(s, s.get(User, uid)) == ("email" if smtp else "step")


def test_replacing_a_step_does_not_prove_it(monkeypatch, mail):
    monkeypatch.setattr(settings, "smtp_host", "")
    uid = _user("st-ana")
    key, _ = _enrol(uid, proven=False)
    c = _confirmed(uid, "st-ana", key)
    new = _shown_key(c.post("/account/second-step/key").text)
    assert c.post("/account/second-step", data={"code": _code(new)}).status_code == 200
    with SessionLocal() as s:
        assert s.query(UserMfa).filter_by(user_id=uid).one().proven is False


def test_the_admin_turning_it_on_is_never_locked_out(monkeypatch, capsys):
    """…and doesn't vouch for themselves by turning it on: theirs is settled first."""
    from app import cli
    monkeypatch.setattr(settings, "smtp_host", "")
    boss = _user("st-boss", admin=True)
    key, _ = _enrol(boss, proven=False)
    c = _signed_in(boss, mfa=True)
    r = c.post("/users/security/require", data={"end_tokens": "1"})
    assert "mfa-confirm+st-boss" in r.headers["location"]
    with SessionLocal() as s:
        assert not second_step.required(s) and second_step.doubt(s, s.get(User, boss)) == "step"
    assert cli.main(["mfa-confirm", "st-boss"]) == 0
    assert "msg=" in c.post("/users/security/require", data={}).headers["location"]
    assert _inside(c)
    assert _sign_in_code("st-boss", _code(key))[1].headers["location"] == "/account"


def test_with_the_environment_setting_the_way_back_is_the_command_line(monkeypatch, capsys):
    from app import cli
    monkeypatch.setattr(settings, "smtp_host", "")
    boss = _user("st-boss", admin=True)
    key, _ = _enrol(boss, proven=False)
    monkeypatch.setattr(settings, "mfa_required", True)
    with SessionLocal() as s:
        second_step.startup(s)
    assert _sign_in_code("st-boss", _code(key))[1].status_code == 403
    assert cli.main(["mfa-confirm", "st-boss"]) == 0
    assert _sign_in_code("st-boss", _code(key))[1].status_code == 303


def test_only_an_admin_confirms_and_only_after_confirming_themselves(mail):
    uid = _user("st-ana")
    _enrol(uid, proven=False)
    ben = _signed_in(_user("st-ben"), mfa=False)
    assert ben.post(f"/users/{uid}/second-step/confirm").status_code == 403
    boss = _user("st-boss", admin=True)
    r = _signed_in(boss, mfa=True).post(f"/users/{uid}/second-step/confirm")
    assert r.headers["location"].startswith("/account/confirm")
    with SessionLocal() as s:
        assert second_step.doubt(s, s.get(User, uid)) == "step"


def test_reminders_go_once_a_day_and_carry_no_link(mail):
    _user("st-ana")
    admin = _boss()
    page = admin.get("/users").text
    assert "whoever can read their email can do it for them" in page
    mail.clear()
    admin.post("/users/security/remind")
    admin.post("/users/security/remind")
    [note] = [m for m in mail if m[0] == "st-ana@example.test"]
    assert not re.search(r"[A-Za-z0-9_-]{43}", note[2])


# --------------------------------------------------------------------------- §4.2: a password someone else chose
FIRST = "given by the admin"


def _created(admin, email="st-ana@example.test"):
    admin.post("/users/create", data={"username": "st-ana", "password": FIRST, "email": email})
    with SessionLocal() as s:
        return s.query(User).filter_by(username="st-ana").one().id


def _choose(c, new="only mine 1"):
    return c.post("/second-step/password", data={"password": new, "confirm": new,
                                                 "next": "/account"})


def test_a_password_an_admin_chose_opens_nothing_until_its_owner_chooses(mail):
    admin = _boss()
    uid = _created(admin)
    c = _browser()
    r = _password(c, "st-ana", FIRST)
    assert r.headers["location"] == "/second-step/password?next=%2Faccount" and not _inside(c)
    api = c.post("/api/v1/auth/login", json={"username": "st-ana", "password": FIRST})
    assert api.json()["choose_password"] and api.json()["mfa_required"]     # both: see §4.2
    assert api.status_code == 403 and "access" not in api.json()
    assert _choose(c, FIRST).status_code == 400 and not _inside(c)         # the same one
    with SessionLocal() as s:
        assert s.get(User, uid).last_login_at is None
    assert _choose(c).headers["location"] == "/account" and _inside(c)
    assert _password(_browser(), "st-ana", FIRST).status_code == 401
    # The admin's actions work again, and none lets them in.
    assert "cleared" not in admin.post(f"/users/{uid}/second-step/clear").headers["location"]
    assert not _choose(_browser()).headers["location"].startswith("/account")


def test_the_code_comes_before_choosing_a_password(mail):
    uid = _user("st-ana", password_chosen_by="other")
    key, _ = _enrol(uid)
    c = _browser()
    assert _password(c, "st-ana").headers["location"].startswith("/second-step?")
    assert _choose(c).headers["location"].startswith("/login")
    r = c.post("/second-step", data={"code": _code(key), "next": "/account"})
    assert r.headers["location"].startswith("/second-step/password") and not _inside(c)
    _choose(c)
    assert _inside(c)


@pytest.mark.parametrize("known", ["other", "earlier"])
@pytest.mark.parametrize("smtp", [False, True], ids=["no email", "email"])
def test_no_chain_of_admin_actions_opens_an_account_whose_password_they_know(
        known, smtp, mail, monkeypatch):
    if not smtp:
        monkeypatch.setattr(settings, "smtp_host", "")
    admin = _boss()
    uid = _user("st-ana", password_chosen_by=known, last_login_at=datetime.now(timezone.utc))
    _enrol(uid)
    _require()
    mail.clear()
    for action in ("clear", "link", "confirm"):
        r = admin.post(f"/users/{uid}/second-step/{action}")
        assert r.status_code == 303 and "err=" in r.headers["location"], action
    with SessionLocal() as s:
        assert second_step.enrolled(s, s.get(User, uid))
        s.query(UserMfa).filter_by(user_id=uid).delete()        # none set up yet
        s.commit()
    r = admin.post(f"/users/{uid}/second-step/link")
    assert r.status_code == 303 and "err=" in r.headers["location"]
    c = _browser()
    _password(c, "st-ana")
    assert not _inside(c)
    # Their own next password ends it.
    with SessionLocal() as s:
        reset = authn.create_reset_token(s, s.get(User, uid))
    _browser().post(f"/reset/{reset}", data={"password": "only mine 1", "confirm": "only mine 1"})
    with SessionLocal() as s:
        assert s.get(User, uid).password_chosen_by is None
        assert not second_step.admin_may_know_password(s.get(User, uid))


def test_an_account_nobody_signed_in_to_can_be_handed_a_link(mail, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "")
    admin = _boss()
    _require()
    uid = _created(admin)
    page = admin.post(f"/users/{uid}/second-step/link")
    link = re.search(r"/second-step/link#([\w-]+)", page.text).group(1)
    c = _browser()
    _password(c, "st-ana", FIRST)
    c.post("/second-step/link", data={"link": link})
    key = _shown_key(c.post("/second-step/setup/key").text)
    done = c.post("/second-step/setup", data={"code": _code(key), "next": "/account"})
    assert "/second-step/password?next=" in done.text and not _inside(c)
    _choose(c)
    assert _inside(c)
    # Behind a proxy that signs people in, "never signed in" isn't recorded.
    monkeypatch.setattr(settings, "auth_proxy_header_trust", True)
    with SessionLocal() as s:
        user = User(auth_source="local", password_chosen_by="earlier")
        assert second_step.admin_may_know_password(user)


@pytest.mark.parametrize("known", ["other", "earlier"])
def test_an_sso_accounts_known_password_is_not_turned_back_on(known, mail):
    admin = _boss()
    uid = _user("st-ana", auth_source="oidc", external_subject="oidc:st-ana-sub",
                password_chosen_by=known)
    assert "err=" in admin.post(f"/users/{uid}/password-sign-in").headers["location"]
    c = _browser()
    assert _password(c, "st-ana").status_code == 401 and not _inside(c)


def test_the_operators_password_is_changed_at_the_next_sign_in(capsys):
    from app import cli
    _user("st-ana")
    assert cli.main(["set-password", "st-ana", "--password", FIRST]) == 0
    c = _browser()
    assert "/second-step/password" in _password(c, "st-ana", FIRST).headers["location"]
    assert not _inside(c)


def test_a_known_password_from_before_changes_nothing_at_sign_in():
    _user("st-ana", password_chosen_by="earlier")
    c = _browser()
    assert _password(c, "st-ana").headers["location"] == "/account" and _inside(c)
    r = c.post("/account/password", data={"current_password": PW, "password": "only mine 1",
                                          "confirm": "only mine 1"})
    assert "err=" not in r.headers["location"] and _inside(c)
    with SessionLocal() as s:
        assert s.query(User).filter_by(username="st-ana").one().password_chosen_by is None


# --------------------------------------------------------------------------- §5: the first SSO sign-in to an existing account
def _untouched(uid):
    with SessionLocal() as s:
        u = s.get(User, uid)
        return (u.auth_source, u.external_subject, u.is_admin) == ("local", None, False)


@pytest.mark.parametrize("amr", [["mfa"], None])
def test_a_first_sso_link_takes_the_accounts_own_code_and_waits_for_it(amr, monkeypatch, mail):
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    claims = {"amr": amr} if amr else {}
    c, r = _sso(monkeypatch, "st-ana", **claims)
    assert r.headers["location"].startswith("/second-step?") and not _inside(c)
    assert _untouched(uid)
    assert _password(_browser(), "st-ana").status_code == 303                # still theirs
    r = c.post("/second-step", data={"code": _code(key), "next": "/account"})
    assert r.headers["location"] == "/account" and _inside(c)
    with SessionLocal() as s:
        u = s.get(User, uid)
        assert (u.auth_source, u.external_subject) == ("oidc", "oidc:st-ana-sub")


def test_a_first_sso_link_with_no_step_waits_for_the_emailed_link(monkeypatch, mail):
    uid = _user("st-ana")
    _require()
    c, r = _sso(monkeypatch, "st-ana", amr=["mfa"])
    assert r.headers["location"].startswith("/second-step/setup") and _untouched(uid)
    r = c.post("/second-step/link", data={"link": _link_in(mail)})
    assert r.headers["location"] == "/second-step/setup?next=%2Faccount" and _untouched(uid)
    key = _shown_key(c.post("/second-step/setup/key").text)
    assert _untouched(uid)
    c.post("/second-step/setup", data={"code": _code(key)})
    assert _inside(c) and not _untouched(uid)


# --------------------------------------------------------------------------- §5: one spelling per address
@pytest.mark.parametrize("host", ["trips.example.test", "TRIPS.example.test.",
                                  "trips.example.test..", "trips.example.test:443",
                                  "Trips.Example.Test.:443"])
@pytest.mark.parametrize("setting", ["trips.example.test", "Trips.example.test."])
def test_an_address_that_requires_sso_does_however_it_is_spelled(setting, host, monkeypatch):
    for name, value in {"oidc_enabled": True, "oidc_issuer": "https://idp.test",
                        "oidc_client_id": "st", "oidc_force_api_login": True,
                        "oidc_hosts": "trips.example.test",
                        "oidc_force_hosts": setting}.items():
        monkeypatch.setattr(settings, name, value)
    _user("st-ana")
    c = _browser()
    r = c.post("/login", data={"username": "st-ana", "password": PW}, headers={"host": host})
    assert r.headers["location"].startswith("/oidc/login") and not _inside(c)
    assert c.post("/api/v1/auth/login", json={"username": "st-ana", "password": PW},
                  headers={"host": host}).status_code == 403


# --------------------------------------------------------------------------- §4: guessing codes
def _guess(c, times, ip="203.0.113.5"):
    for _ in range(times):
        r = c.post("/second-step", data={"code": "000000x"}, headers={"x-forwarded-for": ip})
    return r.status_code


def _typing_code(name="st-ana"):
    c = _browser()
    _password(c, name)
    return c


def test_guessing_codes_tells_the_person_once_a_day(mail):
    uid = _user("st-ana")
    _enrol(uid)
    mail.clear()
    limit = settings.login_rate_limit
    assert _guess(_typing_code(), limit) == 401 and _guess(_typing_code(), 1) == 429
    assert _guess(_typing_code(), limit, "203.0.113.6") == 401
    assert [m[0] for m in mail] == ["st-ana@example.test"] and "wrong codes" in mail[0][2]
    assert [e[0] for e in _events(uid)].count("mfa_codes_blocked") == 2


def test_each_wait_is_longer_and_a_right_code_ends_it():
    from app.auth import Backoff
    b, now = Backoff(3), 1_000_000.0
    for wait in (900, 3600, 21600, 86400, 86400):
        assert [b.record("k", now) for _ in range(3)] == [False, False, True]
        assert b.blocked("k", now + wait - 1) and not b.blocked("k", now + wait)
        now += wait
    b.reset("k")
    assert [b.record("k", now) for _ in range(3)] == [False, False, True]
    assert not b.blocked("k", now + 900)
    b.take_back("k")                                       # that third one was right after all
    assert not b.blocked("k") and b.record("k") is True


def test_a_guesser_cannot_lock_the_person_out(mail):
    """From one address, or from as many as they like."""
    uid = _user("st-ana")
    key, codes = _enrol(uid)
    known, r = _sign_in_code("st-ana", _code(key))                  # a browser of theirs
    assert r.status_code == 303
    _renew(uid)
    limit = settings.login_rate_limit
    _guess(_typing_code(), limit, "203.0.113.5")
    elsewhere = _typing_code()                                              # another address: fine
    assert elsewhere.post("/second-step", data={"code": _code(key)},
                          headers={"x-forwarded-for": "198.51.100.7"}).status_code == 303
    _renew(uid)
    c = _typing_code()
    for n in range(6 * limit):                                       # a new address every time
        last = _guess(c, 1, f"203.0.113.{n}")
    assert last == 429                                               # the ceiling
    fresh = _typing_code()
    ask = {"code": _code(key), "next": "/account"}
    there = {"x-forwarded-for": "198.51.100.8"}
    assert fresh.post("/second-step", data=ask, headers=there).status_code == 429
    # …which doesn't stop a browser they have used, or a recovery code anywhere.
    known.cookies.delete(settings.auth_cookie_name)
    _password(known, "st-ana")
    assert known.post("/second-step", data=ask, headers=there).status_code == 303
    assert fresh.post("/second-step", data={"code": codes[0]}, headers=there).status_code == 303


def test_a_known_browser_is_only_good_for_its_own_account():
    ana, ben = _user("st-ana"), _user("st-ben")
    key, _ = _enrol(ana)
    _enrol(ben)
    c, _ = _sign_in_code("st-ana", _code(key))
    cookie = c.cookies[second_step.KNOWN_COOKIE]
    assert not _inside(_browser(), _bearer(cookie))
    thief = _browser()
    thief.cookies.set(second_step.KNOWN_COOKIE, cookie)
    _password(thief, "st-ben")
    for n in range(6 * settings.login_rate_limit):
        last = _guess(thief, 1, f"203.0.113.{n}")
    assert last == 429


# --------------------------------------------------------------------------- §4: remembered browsers
def _known(c):
    return next((k.value for k in c.cookies.jar if k.name == second_step.KNOWN_COOKIE), None)


def _is_known(cookie, uid):
    from starlette.requests import Request
    request = Request({"type": "http", "headers": [
        (b"cookie", f"{second_step.KNOWN_COOKIE}={cookie}".encode())]})
    with SessionLocal() as s:
        return second_step.known_browser(request, s, s.get(User, uid)) is not None


def test_a_recovery_code_does_not_make_a_remembered_browser():
    key, codes = _enrol(_user("st-ana"))
    c, r = _sign_in_code("st-ana", codes[0])
    assert r.status_code == 303 and _known(c) is None
    c, r = _sign_in_code("st-ana", _code(key))
    assert _known(c)


@pytest.mark.parametrize("ends", ["set up again", "password", "everywhere"])
def test_a_remembered_browser_ends_with(ends):
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    c, _ = _sign_in_code("st-ana", _code(key))
    cookie = _known(c)
    assert _is_known(cookie, uid)
    with SessionLocal() as s:
        user = s.get(User, uid)
        if ends == "password":
            authn.set_own_password(s, user, "only mine 1")
        elif ends == "everywhere":
            authn.end_sessions(s, user)
            s.commit()
        else:                                   # by a thief first, then by its owner
            version = user.token_version
            second_step.clear(s, user, actor=None)
            _enrol(uid)
            s.query(User).filter_by(id=uid).update({"token_version": version})
            s.commit()
    assert not _is_known(cookie, uid)


def test_remembered_browsers_share_one_ceiling_apart_from_the_rest():
    uid = _user("st-ana")
    key, codes = _enrol(uid)
    browsers = []
    for _ in range(6):
        _renew(uid)
        browsers.append(_sign_in_code("st-ana", _code(key))[0])
    assert len({_known(b) for b in browsers}) == 6
    _renew(uid)
    tried = 0
    for n, b in enumerate(browsers[:5]):
        _password(b, "st-ana")
        for _ in range(12):
            tried += _guess(b, 1, f"203.0.113.{n}") == 401
    assert tried == 2 * settings.login_rate_limit
    # A browser nobody has used is counted apart, and a recovery code still works.
    assert _typing_code().post("/second-step", data={"code": _code(key)}).status_code == 303
    assert _typing_code().post("/second-step", data={"code": codes[0]}).status_code == 303


@pytest.mark.parametrize("wait_days", [0, 26, 29.98])
@pytest.mark.parametrize("resets", [None, 1, 20, 60], ids=[
    "no reset", "reset at once", "reset at the ceiling", "reset when used up"])
def test_a_month_of_guessing(monkeypatch, mail, wait_days, resets):
    """The number in SPEC-17 §4. A new address every time, and with several
    remembered browsers, trying again the moment it is let, for three months:
    at once, or saving the first month's tries up for the start of the second, a few
    days or minutes before it. And with a reset at every moment that may pay."""
    from starlette.requests import Request
    from starlette.responses import Response
    uid = _user("st-ana")
    _user("st-boss", admin=True)
    _enrol(uid)
    start = time.time()
    clock = [start]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(second_step, "_now",
                        lambda: datetime.fromtimestamp(clock[0], timezone.utc))
    tried, n = [], 0
    with SessionLocal() as s:
        user = s.get(User, uid)
        cookies = [None]
        for browser in range(5):
            resp = Response()
            second_step.remember_browser(Request({"type": "http", "headers": []}), resp, s, user,
                                         f"browser{browser}")
            cookies.append(resp.headers["set-cookie"].split(";")[0])

        def guess(cookie):
            headers = [(b"x-forwarded-for", f"203.0.{n // 250 % 250}.{n % 250}".encode())]
            if cookie:
                headers.append((b"cookie", cookie.encode()))
            got = second_step.try_code(Request({"type": "http", "headers": headers, "client": None}),
                                       s, user, "000000x")
            assert not got
            if got is False:
                tried.append(clock[0])
            return got is False
        if wait_days:
            guess(None), guess(cookies[1])               # starts both months
            clock[0] += wait_days * 86400
        while clock[0] < start + 90 * 86400:
            # Whoever reads the mailbox too resets the password when it may help.
            for cookie in cookies * (4 if resets else 1):
                if resets and s.query(UserMfa.wrong).filter_by(user_id=uid).scalar() >= resets:
                    second_step.give_back(s, user)
                n += 1
                while guess(cookie):
                    n += 1
            waits = [v[2] for b in second_step._ceilings.values() for v in b._seen.values()]
            clock[0] = min([w for w in waits if w > clock[0]] + [clock[0] + 6 * 3600]) + 1

    def most(seconds):
        return max(sum(t <= u < t + seconds for u in tried) for t in sorted(set(tried)))
    print("tries in an hour, a day, 30 days:", most(3600), most(86400), most(30 * 86400))
    assert most(3600) <= (120 if resets else 80)
    assert most(30 * 86400) <= (320 if resets else 200)
    assert 1 - (1 - 3e-6) ** 320 < 1 / 1000              # three codes in a million are good
    told = [m for m in mail if "refused" in m[2]]
    assert {m[0] for m in told} >= {"st-ana@example.test", "st-boss@example.test"}


def test_the_allowance_is_kept_through_a_restart_and_ended_by_the_person(mail):
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    mine, _ = _sign_in_code("st-ana", _code(key))
    _renew(uid)
    c = _typing_code()
    tried = 0
    for n in range(130):
        _forget_tries()                                              # as a restart does
        tried += _guess(c, 1, f"203.0.113.{n}") == 401
    assert tried == second_step._BUDGET[False]
    assert _typing_code().post("/second-step", data={"code": _code(key)}).status_code == 429
    # They change their password, with a code, in the browser they use.
    r = mine.post("/account/password", data={"current_password": PW, "password": "only mine 1",
                                             "confirm": "only mine 1", "code": _code(key)})
    assert "Password+changed" in r.headers["location"]
    _renew(uid)
    new = _browser()
    _password(new, "st-ana", "only mine 1")
    assert new.post("/second-step", data={"code": _code(key)}).status_code == 303
    assert _is_known(_known(mine), uid)


def test_a_reset_link_keeps_the_browser_it_was_used_in(mail):
    """Told that someone is guessing, they reset their password. That mustn't
    leave them behind the guesser's ceiling."""
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    mine, _ = _sign_in_code("st-ana", _code(key))
    other, _ = (_renew(uid), _sign_in_code("st-ana", _code(key)))[1]
    _renew(uid)
    for n in range(30):
        _guess(_typing_code(), 1, f"203.0.113.{n}")
    with SessionLocal() as s:
        reset = authn.create_reset_token(s, s.get(User, uid))
    mine.post(f"/reset/{reset}", data={"password": "only mine 1", "confirm": "only mine 1"})
    assert _is_known(_known(mine), uid) and not _is_known(_known(other), uid)
    mine.cookies.delete(settings.auth_cookie_name)
    _password(mine, "st-ana", "only mine 1")
    assert mine.post("/second-step", data={"code": _code(key)}).status_code == 303


def test_new_recovery_codes_take_a_code_from_the_app_and_are_few():
    uid = _user("st-ana")
    key, codes = _enrol(uid)
    c = _confirmed(uid, "st-ana", key)
    page = "/account/second-step/codes"
    for wrong in ("", "000000x", codes[0]):
        assert c.post(page, data={"code": wrong}).status_code == 400
    for n in range(4):
        _renew(uid)
        assert c.post(page, data={"code": _code(key)}).status_code == (200 if n < 3 else 429)
    # The confirmation's own code was spent on the confirmation.
    assert c.post(page, data={"code": _code(key)}).status_code == 400


def test_the_log_cannot_be_flooded(mail, monkeypatch):
    uid = _user("st-ana")
    _enrol(uid)
    with SessionLocal() as s:
        second_step.clear(s, s.get(User, uid), actor=None)
        for n in range(40):
            s.add(AccountEvent(user_id=uid, actor_id=uid, action="mfa_recovery_made"))
            s.add(AccountEvent(user_id=uid, actor_id=uid, action="email_changed", detail="x"))
        s.commit()
    text = _signed_in(uid, mfa=False).get("/account").text
    log = text[text.index("Recent changes to how"):]
    log = log[:log.index("</details>")]
    assert log.count("<li>") == 4
    assert log.index("second step set up") < log.index("new recovery codes made")
    assert "second step cleared" in log and "40 times" in log


# --------------------------------------------------------------------------- §3.1: what the admin was shown
def _swap_email(uid, address):
    with SessionLocal() as s:
        assert not authn.set_user_email(s, s.get(User, uid), address, actor=None, proven=False)


@pytest.mark.parametrize("action,setup", [
    ("second-step/confirm", {"email_unproven_at": datetime.now(timezone.utc)}),
    ("second-step/link", {"email": None}), ("second-step/clear", {}), ("reset-link", {}),
    ("password-sign-in", {"auth_source": "oidc", "external_subject": "oidc:st-ana-sub"})])
def test_an_admin_acts_only_on_what_they_were_shown(action, setup, mail):
    admin = _boss()
    uid = _user("st-ana", **setup)
    if action == "second-step/clear":
        _enrol(uid)
    if action == "second-step/link":
        _require()
    url = f"/users/{uid}/{action}"
    assert f'action="{url}"' in admin.get("/users").text
    seen = _shown(admin, url)
    _swap_email(uid, "thief@evil.example")
    mail.clear()
    for stale in (seen, "", "x" * 40):
        r = admin.post(url, data={"seen": stale})
        assert "changed+since" in r.headers["location"], stale
    assert not mail
    with SessionLocal() as s:
        user = s.get(User, uid)
        assert second_step.email_doubted(user) and user.auth_source == setup.get(
            "auth_source", "local")
        assert second_step.enrolled(s, user) == (action == "second-step/clear")


def test_a_step_set_up_again_is_not_the_one_the_admin_saw(monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "")
    admin = _boss()
    uid = _user("st-ana")
    _enrol(uid, proven=False)
    url = f"/users/{uid}/second-step/confirm"
    seen = _shown(admin, url)
    with SessionLocal() as s:
        user = s.get(User, uid)
        key = second_step.begin(s, user)["key"].replace(" ", "")
        assert second_step.finish(s, user, _code(key), replacing=True)
    assert "changed+since" in admin.post(url, data={"seen": seen}).headers["location"]
    with SessionLocal() as s:
        assert second_step.doubt(s, s.get(User, uid)) == "step"


def test_a_change_at_the_very_moment_of_the_click(mail):
    """Whichever comes first, the admin's word is never on an address they didn't see."""
    admin = _boss()
    uid = _user("st-ana")
    url = f"/users/{uid}/second-step/confirm"
    for n in range(12):
        _swap_email(uid, f"new{n}@example.test")
        seen = _shown(admin, url)
        start = threading.Barrier(2)

        def swap():
            start.wait()
            _swap_email(uid, f"thief{n}@evil.example")
        t = threading.Thread(target=swap)
        t.start()
        start.wait()
        admin.post(url, data={"seen": seen})
        t.join()
        with SessionLocal() as s:
            user = s.get(User, uid)
            assert user.email.startswith("thief") and second_step.email_doubted(user)


def test_an_emailed_link_never_follows_an_address_changed_meanwhile(mail, monkeypatch):
    """A guard, not a past fault: a thief asks for the link and changes the address at once."""
    uid = _user("st-ana")
    real = second_step.make_link

    def slowly(session, user, *a, **kw):
        opaque = real(session, user, *a, **kw)
        _swap_email(uid, "thief@evil.example")           # after the link, before the mail
        return opaque
    monkeypatch.setattr(second_step, "make_link", slowly)
    with SessionLocal() as s:
        assert second_step.email_link(s, s.get(User, uid)) == "sent"
    assert [m[0] for m in mail if "Set up your second step" in m[1]] == ["st-ana@example.test"]


# --------------------------------------------------------------------------- §3.1: an admin's stolen password
def _powers(c, uid):
    """What decides who gets in, tried by `c`; those that worked."""
    done = []
    with SessionLocal() as s:
        s.get(User, uid).email_unproven_at = datetime.now(timezone.utc)
        s.commit()
    for name, url, data in [
            ("confirm", f"/users/{uid}/second-step/confirm", {}),
            ("link", f"/users/{uid}/second-step/link", {}),
            ("clear", f"/users/{uid}/second-step/clear", {}),
            ("make admin", f"/users/{uid}/admin", {}),
            ("create admin", "/users/create", {"username": "st-new", "password": "x",
                                               "is_admin": "1"}),
            ("require", "/users/security/require", {})]:
        r = c.post(url, data=data)
        if r.status_code == 200 or "msg=" in r.headers["location"]:
            done.append(name)
    return done


def test_an_admins_password_alone_vouches_for_nobody(mail, monkeypatch):
    monkeypatch.setattr(settings, "smtp_host", "")
    boss, uid = _user("st-adm", admin=True), _user("st-ana")
    thief = _signed_in(boss, mfa=False)
    key = _own_set_up(thief, mail)
    _renew(boss)
    thief.post("/account/confirm", data={"next": "/users", "password": PW, "code": _code(key)})
    assert _powers(thief, uid) == []
    # Without a step of their own an admin still runs the server, but settles nothing.
    ben = _user("st-ben", admin=True)
    plain = _confirmed(ben, "st-ben")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example.test")
    assert _powers(plain, uid) == ["make admin", "create admin"]


@pytest.mark.parametrize("make_admin", ["1", ""])
def test_an_account_made_with_an_admins_password_waits_for_a_proven_admin(mail, make_admin):
    """Before anyone uses a second step, with the thief's own address on it."""
    boss = _boss()
    thief = _signed_in(_user("st-adm", admin=True), mfa=False)
    thief.post("/users/create", data={"username": "st-evil", "password": "given 1",
                                      "is_admin": make_admin, "email": "attic@evil.example"})
    assert "This is them" in boss.get("/users").text
    boss.post("/users/security/require")
    mail.clear()
    c = _browser()
    _password(c, "st-evil", "given 1")
    c.post("/second-step/setup/link")
    assert not [m for m in mail if m[0] == "attic@evil.example"] and not _inside(c)
    # One a proven admin makes doesn't wait.
    boss.post("/users/create", data={"username": "st-new", "password": "given 1",
                                     "email": "new@example.test"})
    _password(_browser(), "st-new", "given 1")
    assert [m[0] for m in mail if "Set up your second step" in m[1]] == ["new@example.test"]


def test_the_page_lists_new_accounts_and_admins_before_it_is_turned_on(mail):
    admin = _boss()
    old = datetime.now(timezone.utc) - timedelta(days=90)
    _user("st-old", created_at=old)
    _user("st-elder", created_at=old, admin=True)           # nobody knows since when
    named = _user("st-named", created_at=old)
    admin.post(f"/users/{named}/admin")
    admin.post("/users/create", data={"username": "st-evil", "password": "x", "is_admin": "1",
                                      "email": "attic@evil.example"})
    page = admin.get("/users").text
    new = page[page.index("Every other admin, and accounts from the last 30 days"):]
    new = new[:new.index("</ul>")]
    assert "st-elder</b>, <b>admin</b>" in new
    assert "st-old" not in new and "st-evil</b>, <b>admin</b>" in new
    assert "by st-boss" in new and re.search(r"st-named</b>, <b>admin</b>.*?made an admin", new, re.S)
    # One more since the page was opened: look again.
    seen = _shown(admin, "/users/security/require")
    _user("st-late", admin=True)
    r = admin.post("/users/security/require", data={"seen": seen})
    assert "err=" in r.headers["location"]
    with SessionLocal() as s:
        assert not second_step.required(s)


# --------------------------------------------------------------------------- the smaller ones
def test_a_token_cannot_connect_an_app():
    uid = _user("st-ana")
    made, _, ids = _credentials(uid, mfa=False)
    url = _authorize(ids["client_id"], "x" * 43)
    for kind in ("access", "pat", "oauth"):
        assert _browser().get(url, headers=_bearer(made[kind])).status_code == 403
        assert _browser().post("/oauth/authorize", headers=_bearer(made[kind]),
                               data={"decision": "allow"}).status_code == 403
    both = _signed_in(uid, mfa=False)
    assert both.get(url, headers=_bearer(made["pat"])).status_code == 403
    assert both.get(url).status_code == 200


def test_an_apps_first_sign_in_ends_in_the_app(mail):
    uid = _user("st-ana")
    _require()
    with SessionLocal() as s:
        cid = oauth.register_client(s, name="st-client", redirect_uris=[CALLBACK])[0].id
    start = _authorize(cid, "x" * 43)
    c = _browser()
    login = urlparse(c.get(start).headers["location"])
    nxt = parse_qs(login.query)["next"][0]
    _password(c, "st-ana", nxt=nxt)
    onward = c.post("/second-step/link", data={"link": _link_in(mail)}).headers["location"]
    assert parse_qs(urlparse(onward).query)["next"] == [nxt] and nxt.startswith("/oauth/authorize?")
    assert uid


def test_with_a_proxy_turning_it_off_takes_a_code(monkeypatch):
    monkeypatch.setattr(settings, "auth_proxy_header_trust", True)
    monkeypatch.setattr(settings, "auth_proxy_mfa_trusted", True)
    boss = _user("st-boss", admin=True, auth_source="proxy", password_hash=None,
                 external_subject="proxy:st-boss")
    _require()
    c, header = _browser(), {settings.auth_proxy_header: "st-boss"}
    c.post("/account/confirm", data={"next": "/users", "username": "st-boss"}, headers=header)
    assert "err=" in c.post("/users/security/stop", headers=header).headers["location"]
    key, _ = _enrol(boss)
    c.post("/account/confirm", data={"next": "/users", "username": "st-boss",
                                     "code": _code(key)}, headers=header)
    assert "msg=" in c.post("/users/security/stop", headers=header).headers["location"]


@pytest.mark.parametrize("cookie,path", [
    ("rundere_second_step", "/second-step"), ("rundere_confirm", "/account/second-step"),
    (None, "/account"), ("rundere_known_browser", "/second-step")])
def test_a_signature_that_is_not_ascii_is_a_no_not_a_crash(cookie, path):
    c = _browser()
    raw = f"{cookie or settings.auth_cookie_name}=a.b.é".encode("latin-1")
    assert c.get(path, headers={b"cookie": raw}).status_code in (303, 401)


def test_which_passwords_the_upgrade_marks_as_known():
    """0069: only a reset, an own change on record, or having set the server up
    shows that the owner chose it."""
    import importlib.util

    import sqlalchemy as sa
    spec = importlib.util.spec_from_file_location(
        "m0069", ROOT / "alembic/versions/0069_second_step.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = sa.create_engine("sqlite://")
    day = lambda n: datetime(2026, 1, n)  # noqa: E731
    with db.begin() as conn:
        for model in (User, PasswordResetToken, AccountEvent):
            model.__table__.create(conn)
        for n, (name, admin, pw) in enumerate([
                ("boss", True, "x"), ("made", False, "x"), ("reset", False, "x"),
                ("own", False, "x"), ("reset-then-set", False, "x"), ("sso", False, None)], 1):
            conn.execute(User.__table__.insert().values(
                id=name, username=name, is_admin=admin, password_hash=pw, created_at=day(n)))
        for name in ("reset", "reset-then-set"):
            conn.execute(PasswordResetToken.__table__.insert().values(
                user_id=name, token_hash=name, expires_at=day(20), used_at=day(10)))
        for uid, actor in (("own", "own"), ("reset-then-set", None)):
            conn.execute(AccountEvent.__table__.insert().values(
                user_id=uid, actor_id=actor, action="password_set", at=day(12)))
        module._who_chose_the_passwords(conn)
        marked = {u for u, by in conn.execute(sa.select(
            User.__table__.c.id, User.__table__.c.password_chosen_by)) if by == "earlier"}
    assert marked == {"made", "reset-then-set"}


# --------------------------------------------------------------------------- §3.2: what was given away
def _linked(c, trip, name="Ben", join=True):
    """Invite on the web and, unless told otherwise, join from another server. Returns
    that server's sign-in, or the invitation's code."""
    r = c.post(f"/api/v1/trips/{trip}/links", json={"role": "viewer", "name": name})
    if r.status_code == 401:                                 # a browser, not an app
        with SessionLocal() as s:
            uid = s.get(Trip, trip).owner_id
            user = s.get(User, uid)
            _, code = trip_links.invite(s, user, s.get(Trip, trip), role="viewer", name=name)
    else:
        assert r.status_code == 201, r.text
        code = r.json()["url"].split("#")[1]
    if not join:
        return code
    credential = secrets.token_urlsafe(32)
    assert _join(code, credential).status_code == 200
    return credential


def _join(code, credential=None):
    return _browser().post("/link/v1/join", json={
        "code": code, "credential": credential or secrets.token_urlsafe(32), "name": "Benji",
        "server_id": "6f1c7a52-0000-4000-8000-000000000001", "server": "ben.example.test"})


def _guest_gets(credential):
    return _browser().get("/link/v1/trip", headers=_bearer(credential)).status_code


def _access(c):
    page = c.get("/account/access").text
    return page, re.search(r'name="seen" value="(\w+)"', page).group(1)


def _all_right(c, **data):
    return c.post("/account/access", data={"done": "1", "seen": _access(c)[1], **data})


def _link_rows(trip):
    with SessionLocal() as s:
        return [(r.name, r.made_with) for r in s.query(TripLink).filter_by(trip_id=trip)]


@pytest.mark.parametrize("off_site", ["https://evil.example/x", "//evil.example",
                                      "/\\evil.example", "/ok\r\nX: 1"])
def test_the_review_page_never_leads_off_the_site(off_site):
    uid = _user("st-ana")
    _enrol(uid)
    ana = _signed_in(uid, mfa=True)
    assert "evil" not in ana.get("/account/access", params={"next": off_site}).text
    assert _all_right(ana, next=off_site).headers["location"] == "/"


@pytest.mark.parametrize("answer", ["keep", "remove"])
def test_links_a_password_made_wait_for_the_person(answer, monkeypatch, mail):
    uid = _user("st-ana")
    trip, _ = _hosted_trip(monkeypatch, uid)
    thief = _signed_in(uid, mfa=False)
    joined, unused = _linked(thief, trip), _linked(thief, trip, "Eve", join=False)
    assert _guest_gets(joined) == 200                        # nobody uses a second step here
    _enrol(uid)
    assert _guest_gets(joined) == 404                        # a pause: the copy stays (D-290)
    assert _join(unused).status_code == 404 and _link_rows(trip) == [("Ben", "paused")]
    ana = _signed_in(uid, mfa=True)
    assert "/account/access" in ana.get("/").text
    page, _ = _access(ana)
    assert "Ben" in page and "paused until" in page and "ben.example.test" in page
    if answer == "keep":
        assert _all_right(ana).status_code == 303
        assert _guest_gets(joined) == 200
    else:
        with SessionLocal() as s:
            key = "link:" + s.query(TripLink).filter_by(trip_id=trip).one().id
        assert "Removed." in ana.post("/account/access", data={"remove": key}).text
        assert _guest_gets(joined) == 410
        _all_right(ana)
    assert "/account/access" not in ana.get("/").text
    # What they make themselves, from here on, waits for nothing.
    assert _guest_gets(_linked(ana, trip, "Zoe")) == 200


def test_someone_the_owner_hasnt_let_in_is_not_said_to_see_the_trip(monkeypatch, mail):
    """They can't (SPEC-16 §6), and the page lists who can."""
    uid, kid = _user("st-ana"), _user("st-kid")
    trip, _ = _hosted_trip(monkeypatch, uid)
    with SessionLocal() as s:
        mia = TravelerIdentity(display_name="St Mia", kind="guest", owner_id=uid)
        s.add(mia)
        s.flush()
        s.get(User, kid).traveler_id = mia.id
        s.add(TripTraveler(trip_id=trip, traveler_id=mia.id, awaiting_owner=True))
        s.commit()
        _enrol(uid)
        ana, key = _signed_in(uid, mfa=True), f"roster:{trip}:{mia.id}"
        assert key not in _access(ana)[0]
        s.query(TripTraveler).filter_by(traveler_id=mia.id).update({"awaiting_owner": False})
        s.commit()
        assert key in _access(ana)[0]
        s.query(TripTraveler).filter_by(traveler_id=mia.id).delete()
        s.get(User, kid).traveler_id = None
        s.delete(mia)
        s.commit()


def test_links_pause_while_a_step_is_required_and_the_owner_has_none(monkeypatch, mail):
    uid = _user("st-ana")
    trip, _ = _hosted_trip(monkeypatch, uid)
    c = _signed_in(uid, mfa=False)
    joined, unused = _linked(c, trip), _linked(c, trip, "Eve", join=False)
    _require()
    assert _guest_gets(joined) == 404 and _join(unused).status_code == 404
    assert len(_link_rows(trip)) == 2                        # nothing is deleted
    # The guest can still leave.
    assert _browser().delete("/link/v1/trip", headers=_bearer(joined)).status_code == 204
    with SessionLocal() as s:                                # lifted again: as before
        s.query(ServerSetting).filter_by(key=second_step._REQUIRED).delete()
        s.commit()
    assert _join(unused).status_code == 200


def test_a_step_only_a_password_set_up_answers_for_nothing(monkeypatch, mail):
    """The thief sets one up themselves: links wait for no one yet, and what they
    make isn't the person's; nor can they say that it is."""
    uid = _user("st-ana")
    trip, _ = _hosted_trip(monkeypatch, uid)
    _enrol(uid, proven=False)
    thief = _signed_in(uid, mfa=True)
    joined = _linked(thief, trip)
    assert _link_rows(trip) == [("Ben", None)]
    assert _all_right(thief).status_code == 403
    assert _link_rows(trip) == [("Ben", None)]
    with SessionLocal() as s:                                # an admin says the step is Ana's
        boss = s.get(User, _user("st-boss", admin=True))
        assert second_step.vouch(s, s.get(User, uid), actor=boss)
    assert _guest_gets(joined) == 404


def test_with_a_second_step_only_it_can_invite(monkeypatch, mail):
    uid = _user("st-ana")
    trip, _ = _hosted_trip(monkeypatch, uid)
    _enrol(uid)
    old = _signed_in(uid, mfa=False)                         # as a token an admin kept would
    with SessionLocal() as s:
        user = s.get(User, uid)
        with pytest.raises(trip_links.Refused, match="second step"):
            trip_links.invite(s, user, s.get(Trip, trip), role="viewer", name="Ben")
    assert old and _invitations(trip) == 0


def test_the_owner_is_told_about_other_servers(monkeypatch, mail):
    uid = _user("st-ana")
    trip, _ = _hosted_trip(monkeypatch, uid)
    c = _signed_in(uid, mfa=False)
    code = _linked(c, trip, "Secret name", join=False)
    credential = secrets.token_urlsafe(32)
    for _ in range(2):                                       # a retry isn't a second person
        assert _join(code, credential).status_code == 200
    (a, _, invited), (b, _, joined) = mail
    assert a == b == "st-ana@example.test"
    for body in (invited, joined):
        assert "st-shared" in body and code not in body and credential not in body
        assert "Secret name" not in body and "Benji" not in body and "ben.example" not in body
    _change_email(c, "thief@evil.example")
    mail.clear()
    _linked(c, trip, "Eve")
    assert mail == []                                        # an address in doubt is told nothing
    with SessionLocal() as s:
        s.query(User).filter_by(id=uid).update({"email_unproven_at": None})
        s.commit()
    trip_links._told._hits.clear()
    with SessionLocal() as s:
        link = s.query(TripLink).filter_by(trip_id=trip).first()
        n = sum(trip_links.owner_mail(s, link, s.get(Trip, trip), joined=True) is not None
                for _ in range(50))
    assert n == trip_links._told.limit


def _shared(uid, trip):
    """`trip` shared with st-bea, who can view, and st-cy, who travels on it."""
    bea, cy = _user("st-bea"), _user("st-cy")
    with SessionLocal() as s:
        who = TravelerIdentity(display_name="Cy st", kind="guest")
        s.add(who)
        s.flush()
        s.get(User, cy).traveler_id = who.id
        s.add_all([TripMember(trip_id=trip, user_id=bea),
                   TripTraveler(trip_id=trip, traveler_id=who.id)])
        s.commit()
        return bea, cy, who.id


def _sees(uid, trip):
    return _signed_in(uid, mfa=True).get(f"/trips/{trip}").status_code == 200


def test_the_page_lists_and_removes_what_opens_their_trips(monkeypatch, mail):
    uid, other = _user("st-ana"), _user("st-dan")
    trip, _ = _hosted_trip(monkeypatch, uid)
    theirs, _ = _hosted_trip(monkeypatch, other)
    bea, cy, traveler = _shared(uid, trip)
    key, _ = _enrol(uid)
    made, _, _ = _credentials(uid, mfa=True)
    with SessionLocal() as s:
        old = oauth.create_pat(s, s.get(User, uid), "st-stale", mfa=False)[0].id
        dans = oauth.create_pat(s, s.get(User, other), "st-dans", mfa=False)[0].id
    ana = _signed_in(uid, mfa=True)
    assert _sees(bea, trip) and _sees(cy, trip)              # listing cuts nobody off
    page, seen = _access(ana)
    for name in ("st-bea", "st-cy", "st-stale", "st-client"):
        assert name in page, name
    assert "st-dans" not in page and "st-dan<" not in page
    assert made["pat"] not in page
    ticked = re.findall(r'name="end" value="token:([\w-]+)" checked', page)
    assert ticked == [old]                                   # only the one made without a step
    # Somebody else's, by a made-up form.
    r = ana.post("/account/access", data={"remove": f"token:{dans}"})
    assert "already gone" in r.text
    for bad in ("share:x", "roster:a:b", "roster", ":", "app:", f"roster:{theirs}:{traveler}"):
        assert ana.post("/account/access", data={"remove": bad}).status_code == 200
    with SessionLocal() as s:
        assert s.get(PersonalApiToken, dans).revoked_at is None
        member = s.query(TripMember).filter_by(trip_id=trip).one().id
        grant = s.query(OAuthGrant).filter_by(user_id=uid).one().id
    ana.post("/account/access", data={"remove": f"share:{member}"})
    ana.post("/account/access", data={"remove": f"roster:{trip}:{traveler}"})
    assert not _sees(bea, trip) and not _sees(cy, trip)
    # Enter in a tick box presses the form's first button: it takes nothing away.
    form = ana.get("/account/access").text.split('action="/account/access"')[1]
    assert "name=" not in re.search(r"<button[^>]*>", form).group(0)
    before = _access(ana)[1]
    assert ana.post("/account/access", data={"seen": before}).status_code == 200
    assert _access(ana)[1] == before and "/account/access" in ana.get("/").text
    # The list the person saw is no longer the list.
    r = ana.post("/account/access", data={"done": "1", "seen": seen, "end": f"token:{old}"})
    assert r.status_code == 409 and "Look again" in r.text
    r = _all_right(ana, end=[f"token:{old}", f"token:{dans}"], next="https://evil.example.test")
    assert r.status_code == 303 and r.headers["location"] == "/"
    with SessionLocal() as s:
        assert s.get(PersonalApiToken, old).revoked_at is not None
        assert s.get(PersonalApiToken, dans).revoked_at is None
        assert s.get(OAuthGrant, grant).revoked_at is None
    assert _inside(_browser(), _bearer(made["pat"]))
    ana.post("/account/access", data={"remove": f"app:{grant}"})
    assert not _inside(_browser(), _bearer(made["oauth"]))
    assert key and ("access_reviewed", None) in _events(uid)


def test_the_page_is_for_the_person_in_a_browser(monkeypatch):
    uid = _user("st-ana")
    _hosted_trip(monkeypatch, uid)
    made, _, _ = _credentials(uid, mfa=True)
    for kind in ("access", "pat", "oauth"):
        for call in (_browser().get, _browser().post):
            assert call("/account/access", headers=_bearer(made[kind])).status_code == 403
    assert _browser().get("/account/access").status_code in (303, 401)


def test_the_page_comes_right_after_setting_up_the_first_one(monkeypatch, mail):
    uid, bea = _user("st-ana"), _user("st-eli")
    trip, _ = _hosted_trip(monkeypatch, uid)
    _shared(uid, trip)
    for who, expected in (("st-ana", "/account/access?next="), ("st-eli", None)):
        _require()
        c = _browser()
        _password(c, who)
        c.post("/second-step/link", data={"link": _link_in(mail)})
        page = c.post("/second-step/setup/key").text
        done = c.post("/second-step/setup", data={"code": _code(_shown_key(page)),
                                                  "next": "/trips"})
        assert done.status_code == 200, done.text
        assert ("/account/access" in done.text) is (expected is not None)
        assert ("/account/access" in c.get("/").text) is (expected is not None)
    assert bea


# --------------------------------------------------------------------------- rulings on admins, resets and SSO
def test_every_other_admin_hears_of_a_new_one(monkeypatch, mail):
    admin = _boss()
    _user("st-two", admin=True)
    ana = _user("st-ana")

    def told():
        got = [(to, body) for to, _, body in mail if "was made an admin" in body]
        mail.clear()
        return got
    mail.clear()
    admin.post(f"/users/{ana}/admin")
    got = told()
    assert {"st-boss@example.test", "st-two@example.test"} <= {to for to, _ in got}
    assert "st-ana@example.test" not in {to for to, _ in got}
    assert all("st-ana was made an admin by st-boss" in b for _, b in got)
    admin.post(f"/users/{ana}/admin")                        # and back
    assert told() == []
    admin.post("/users/create", data={"username": "st-new", "password": "x", "is_admin": "1"})
    assert any("st-new" in b for _, b in told())
    admin.post("/users/create", data={"username": "st-plain", "password": "x"})
    assert told() == []
    from app import cli
    cli.main(["make-admin", "st-plain"])
    assert any("st-plain" in b for _, b in told())
    monkeypatch.setattr(settings, "oidc_admin_group", "admins")
    monkeypatch.setattr(settings, "oidc_auto_create", True)
    _sso(monkeypatch, "st-sso", groups=["admins"], email="st-sso@example.test")
    assert any("st-sso" in b for _, b in told())
    monkeypatch.setattr(settings, "auth_proxy_auto_admin", True)
    monkeypatch.setattr(settings, "auth_proxy_header_trust", True)
    from starlette.requests import Request
    name = settings.auth_proxy_header.lower().encode()
    with SessionLocal() as s:
        authn.proxy_account(s, Request({"type": "http", "headers": [(name, b"st-proxy")]}))
    assert any("st-proxy" in b for _, b in told())


def _reset(uid, c=None, pw="only mine 1"):
    with SessionLocal() as s:
        token = authn.create_reset_token(s, s.get(User, uid))
    r = (c or _browser()).post(f"/reset/{token}", data={"password": pw, "confirm": pw})
    assert r.status_code == 303
    return pw


def _use_up(name, pw):
    n = 0
    for i in range(second_step._BUDGET[False] + 5):
        _forget_tries()
        c = _browser()
        _password(c, name, pw)
        n += _guess(c, 1, f"203.0.113.{i}") == 401
    return n


def test_an_emailed_reset_ends_the_pause_twice_a_month(mail, monkeypatch):
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    pw, left = PW, []
    for n in range(4):
        left.append(_use_up("st-ana", pw))
        pw = _reset(uid, pw=f"only mine {n}")
    assert left == [60, 60, 60, 0]
    # A month on, the first of them counts again, not before.
    real = second_step._now
    monkeypatch.setattr(second_step, "_now", lambda: real() + timedelta(days=29))
    with SessionLocal() as s:
        assert not second_step.give_back(s, s.get(User, uid))
    assert key


def test_a_reset_through_a_doubted_address_gives_nothing_back(mail):
    uid = _user("st-ana")
    _enrol(uid)
    assert _use_up("st-ana", PW) == 60
    _swap_email(uid, "thief@evil.example")
    assert _use_up("st-ana", _reset(uid)) == 0


def test_two_resets_at_once_count_once_each(mail):
    uid = _user("st-ana")
    _enrol(uid)
    _use_up("st-ana", PW)
    got = []

    def go():
        with SessionLocal() as s:
            got.append(second_step.give_back(s, s.get(User, uid)))
    threads = [threading.Thread(target=go) for _ in range(6)]
    [t.start() for t in threads], [t.join() for t in threads]
    assert sorted(got) == [False] * 5 + [True]


def test_someone_with_only_sso_reads_words_that_fit(monkeypatch, mail):
    uid = _user("st-ana", auth_source="oidc", external_subject="oidc:st-ana-sub",
                password_hash=None)
    key, _ = _enrol(uid)
    c = _signed_in(uid, mfa=True)
    for page in ("/account", "/account/second-step"):
        assert "takes your sign-in provider and a code" in " ".join(c.get(page).text.split())
    mail.clear()
    with SessionLocal() as s:
        second_step._tell_stopped(s, s.get(User, uid), False)
    body = next(b for to, _, b in mail if to == "st-ana@example.test")
    assert "right password" not in body and "under Account, with a code" not in body
    assert "at that provider" in body and "authenticator app again" in body
    page = " ".join(c.get("/account/access").text.split())
    assert "your password alone" not in page
    trip, _ = _hosted_trip(monkeypatch, uid)
    with SessionLocal() as s:
        mailed = trip_links.owner_mail(s, TripLink(), s.get(Trip, trip), joined=True)
    assert "change your password at your sign-in provider." in mailed[2]
    # What it advises works: a new key ends the pause.
    with SessionLocal() as s:
        user = s.get(User, uid)
        s.query(UserMfa).filter_by(user_id=uid).update({"wrong": 60,
                                                        "wrong_since": second_step._now()})
        s.commit()
        new = second_step.begin(s, user)["key"].replace(" ", "")
        assert second_step.finish(s, user, _code(new), replacing=True, proven=True)
        assert s.query(UserMfa.wrong).filter_by(user_id=uid).scalar() == 0
