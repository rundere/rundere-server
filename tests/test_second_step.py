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
from app import authn_routes, email as email_mod  # noqa: E402
from app.auth import generate_key, hash_key  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (AccountEvent, ApiKey, Base, IngestBatch, MfaRecoveryCode,  # noqa: E402
                        OAuthClient, OAuthCode, OAuthGrant, PasswordResetToken,
                        PersonalApiToken, RefreshToken, ServerSetting, User, UserMfa)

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
    for limiter in (authn_routes._login_by_ip, authn_routes._login_by_user, second_step._links,
                    confirm._attempts):
        limiter._hits.clear()
    _wipe()
    yield sent
    _wipe()


# --------------------------------------------------------------------------- helpers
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


def _enrol(uid):
    """Give `uid` a working second step; returns (key, recovery codes)."""
    with SessionLocal() as s:
        user = s.get(User, uid)
        key = second_step.begin(s, user)["key"].replace(" ", "")
        codes = second_step.finish(s, user, _code(key), replacing=False)
        assert len(set(codes)) == second_step.RECOVERY_CODES
        # The code just used is spent; let the next one be used right away.
        s.query(UserMfa).filter_by(user_id=uid).update({"last_step": None})
        s.commit()
    return key, codes


def _code(key, at=None):
    return second_step.totp(base64.b32decode(key), int((at or time.time()) // 30))


def _renew(uid):
    """As if thirty seconds had passed: the current code can be used again."""
    with SessionLocal() as s:
        s.query(UserMfa).filter_by(user_id=uid).update({"last_step": None})
        s.commit()


def _browser():
    return TestClient(app, follow_redirects=False)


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
    "RefreshToken", "OAuthCode", "OAuthGrant", "PersonalApiToken", "PasswordResetToken", "ApiKey"}
WEB, API = "Web password", "`/api/v1/auth/login`"
OAUTH, STORED = "App or connected assistant (`/oauth/authorize`)", \
    "App refresh token, connected-app grant"
NEW, RESET = "Setup, registration, a household or managed account's link", "Password reset"
IDP, PAT, CAPTURE = "SSO, proxy header", "Personal API token", "Capture key and signed capture"
KEEPS = "keeps what this session had passed"      # not a way in: re-issues your own session
NOT_ONE = "signs nobody in"                       # a signed cookie of its own kind
ISSUERS = {
    "authn.issue_web_token": WEB, "authn._token": API, "authn.issue_access_token": API,
    "authn.create_refresh_token": STORED, "authn.create_reset_token": RESET,
    "authn_routes.login_submit": WEB, "authn_routes.login_form": IDP,
    "authn_routes.api_login": API, "authn_routes.api_refresh": STORED,
    "second_step_routes._open_session": WEB, "second_step_routes.sign_in": WEB,
    "second_step_routes.code_submit": WEB, "second_step_routes.setup_finish": NEW,
    "second_step_routes.own_finish": KEEPS, "second_step_routes.own_remove": KEEPS,
    "second_step_routes.users_setup_link": NEW, "second_step.email_link": NEW,
    "second_step.start": NOT_ONE,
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
}
# Rows with nothing in the code to walk: linked trips aren't built, and the demo
# is tested below.
_NO_ISSUER = {"Linked trips (SPEC-14)", "Demo server"}


def _callers(names):
    found = set()

    def walk(node, module, where):
        for child in ast.iter_child_nodes(node):
            inner = where
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and where is None:
                inner = child.name
            if isinstance(child, ast.Call):
                called = getattr(child.func, "attr", None) or getattr(child.func, "id", None)
                if called in names:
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
        "authn_routes.api_login", "second_step_routes.sign_in"}                     # starting
    # Stored credentials are looked up only in the modules that ask it.
    for model in ("RefreshToken", "OAuthGrant", "PersonalApiToken"):
        used = {p.stem for p in (ROOT / "app").rglob("*.py")
                if re.search(rf"\b{model}\b", p.read_text())}
        # `capture` and `accounts_routes` list and revoke your own; neither accepts one.
        assert used <= {"models", "authn", "oauth", "second_step", "account_purge",
                        "capture", "accounts_routes"}, model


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
    assert [m[0] for m in mail if m[1] == "Run·dere: sign-in security changed"] == [
        "st-boss@example.test"] * 2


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


def test_wrong_codes_are_limited_with_wrong_passwords(monkeypatch):
    uid = _user("st-ana")
    key, _ = _enrol(uid)
    c = _browser()
    _password(c, "st-ana")
    limit = settings.login_rate_limit
    for _ in range(limit - 1):
        assert c.post("/second-step", data={"code": "000000x"}).status_code == 401
    assert _password(_browser(), "st-ana", "wrong").status_code == 401     # the same counter
    r = c.post("/second-step", data={"code": _code(key)})
    assert r.status_code == 429 and not _inside(c)
    # A right one isn't counted: signing in often doesn't lock anyone out.
    for limiter in (authn_routes._login_by_ip, authn_routes._login_by_user):
        limiter._hits.clear()
    for _ in range(limit + 2):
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
                  ).headers["location"] == "/second-step/setup"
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
    assert "Also revoke 1 API token" in admin.get("/users").text
    admin.post("/users/security/require")                       # the box unticked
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
    page = _confirmed(uid, "st-ana", key).post("/account/second-step/codes")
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
    assert c.post("/account/second-step/codes").status_code == 200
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
