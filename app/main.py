"""yonder Phase 0 — FastAPI skeleton (bandit-core / finance-analysis
mold). Surface: /health, /ingest, /admin (SQLAdmin; internal-only in prod via
Traefik routing). Pipeline stages arrive in later phases.
"""
from __future__ import annotations

import contextlib
import logging
from pathlib import Path

from fastapi import FastAPI

import rules as rules_module
from app.config import settings
from app.db import SessionLocal, engine
from app.ingest import router as ingest_router
from app.models import RuleSetting
from app import acting as _acting  # noqa: E402
from app import authn as _authn  # noqa: E402
from app import server_identity

log = logging.getLogger("yonder")



@contextlib.asynccontextmanager
async def lifespan(_app):
    """Startup seeding, then the remote MCP server's session manager (YONDER-108)
    for the app's lifetime. (A lifespan replaces @app.on_event: FastAPI ignores
    on_event handlers once one is set.)"""
    startup()
    from app import mcp_server
    async with mcp_server.lifespan():
        yield


# No PUBLIC schema or docs: the /api/v1 contract is served behind auth at
# /api/v1/openapi.json and /api/v1/docs (YONDER-58, app/api_v1.py).
app = FastAPI(title="Run·dere", version=settings.app_version,
              docs_url=None, redoc_url=None, openapi_url=None,
              lifespan=lifespan)
app.include_router(ingest_router)

# Auth (Yonder 4.0 Phase 1a): login/logout + the /api/v1/auth token flow, plus
# onboarding (first-run setup, register, password reset, Administer → Users).
from app.accounts_routes import router as accounts_router  # noqa: E402
from app.authn_routes import router as authn_router  # noqa: E402
from app.oauth_routes import router as oauth_router  # noqa: E402
from app.oidc_routes import router as oidc_router  # noqa: E402
from app.settings_routes import router as settings_router  # noqa: E402
from app.household_routes import router as household_router  # noqa: E402

app.include_router(authn_router)
app.include_router(accounts_router)
app.include_router(settings_router)
app.include_router(household_router)            # SPEC-16
from app.managed_routes import router as managed_router  # noqa: E402
app.include_router(managed_router)              # SPEC-16 §4.1
app.include_router(oidc_router)
app.include_router(oauth_router)
app.include_router(server_identity.router)      # D-284: /.well-known/rundere
from app.link_routes import router as link_router  # noqa: E402

app.include_router(link_router)                 # SPEC-14 §5.2: /join and /link/v1

# SPEC-13 (D-241): Account › Export my data, and the fresh confirmation its
# download needs. Web only: neither has an /api/v1 or MCP counterpart.
from app.archive_routes import router as archive_router  # noqa: E402
from app.deletion_routes import router as deletion_router  # noqa: E402
from app.confirm import router as confirm_router  # noqa: E402
from app.second_step_routes import router as second_step_router  # noqa: E402
from app.import_routes import router as import_router  # noqa: E402

app.include_router(confirm_router)
app.include_router(second_step_router)          # SPEC-17 (D-287)
app.include_router(archive_router)
app.include_router(import_router)               # D-275: Account › Import my data
app.include_router(deletion_router)

# The JSON API (Phase 3). Every /api/v1/* route (except /api/v1/auth/*) requires
# a bearer access token via Depends(authn.current_user) — always authenticated,
# independent of TX_AUTH_REQUIRED — and is user-scoped through app/scope.py.
from app.api_v1 import router as api_router  # noqa: E402

app.include_router(api_router)

# SPEC-5 §6.8: generating a packing list before the questionnaire is a 409
# whose `detail` stays a plain string (today's apps decode and show it), with
# a machine-readable `code` and the page to send people to.
from fastapi.responses import JSONResponse  # noqa: E402

from planning.runner import PackingProfileRequired  # noqa: E402


@app.exception_handler(PackingProfileRequired)
async def _packing_profile_required(request, exc: PackingProfileRequired):
    return JSONResponse({"detail": exc.detail, "code": exc.code, "url": exc.url},
                        status_code=exc.status_code)


# --- Auth gate (SPEC-4 Workstream B) --------------------------------------
# Master switch is TX_AUTH_REQUIRED. OFF => the app behaves exactly as it did
# pre-4.0 (LAN-only, no login), so existing deployments are untouched until the
# operator creates a user and opts in. ON => every human-UI and /api route
# needs an authenticated user; /admin additionally requires is_admin. /ingest,
# static, and the login/token endpoints stay open.
# Onboarding endpoints (setup/register/reset) are public; /users is admin-only.
# YONDER-107: the OAuth metadata/token/register/revoke endpoints are public
# (they authenticate clients themselves); /oauth/authorize resolves the signed-in
# user itself so it can send them to /login with the WHOLE request as `next`.
# YONDER-108: /mcp answers its own 401 (with the OAuth resource-metadata pointer).
# YONDER-278 (D-202): /about is public, so a visitor who lands on a server (the demo
# included) can find out what it is, how to say it and how to get the app.
# D-287: /second-step comes between the password and the session, so nobody is
# signed in there yet; its pages check their own half-signed-in cookie.
# YONDER-292: of /capture only the setup guide is public (it reads signed out, with
# "sign in to make your key" links). The rest used to be open as a prefix, which
# left every capture route one forgotten check from serving a stranger; the routes
# still check for themselves.
# SPEC-14 §5.2: /join and /link/ are for people and servers with no account here. They
# take an invitation's code or a link's credential, and never look at who is signed in.
# SPEC-16 §6: /household/join is where a one-time household link lands, before the
# person has signed in or has an account. It shows no one's data and changes nothing.
# SPEC-16 §4.1: /household/sign-in is the same for a managed account's sign-in link. Its
# forms take the link's secret, and answer the same for every wrong one.
_PUBLIC_EXACT = {"/health", "/login", "/logout", "/favicon.ico",
                 "/setup", "/register", "/forgot", "/mcp", "/about", "/capture/setup",
                 "/join", "/household/join", "/household/sign-in", "/household/sign-in/finish"}
_PUBLIC_PREFIX = ("/ingest", "/review/static", "/trips/static", "/brand/",
                  "/api/v1/auth/", "/reset/", "/oidc/", "/second-step", "/oauth/", "/.well-known/",
                  "/link/")
_ADMIN_PREFIX = ("/admin", "/users")


@app.exception_handler(_acting.CantAct)
def _cant_act(request, exc):
    """SPEC-16 §4: a stale save tells the person, instead of a bare "not found"."""
    from urllib.parse import quote
    from fastapi.responses import HTMLResponse
    from app.accounts_routes import templates
    if request.headers.get("HX-Request"):          # Home & airports: the page says it then
        return HTMLResponse("", status_code=404, headers={
            "HX-Redirect": f"/review/home?for={quote(request.query_params['for'][:12])}"})
    return templates.TemplateResponse(request, "cant_act.html", {}, status_code=404)


@app.exception_handler(_authn.DeletionPending)
async def _deletion_pending(request, exc):
    """D-242: a locked account's 403 carries the flag the apps read."""
    from fastapi.responses import JSONResponse
    return JSONResponse({"detail": exc.detail, "deletion_pending": True}, status_code=403)


def _is_public(path: str) -> bool:
    return path in _PUBLIC_EXACT or path.startswith(_PUBLIC_PREFIX)


def _resolve_for_gate(request):
    """(user or None, no users exist yet) for the auth gate. Sync: call it off
    the event loop."""
    from app import authn
    with SessionLocal() as session:
        user = authn.resolve_user(session, request)
        if user is not None:
            session.expunge(user)
        no_users = user is None and authn.user_count(session) == 0
    return user, no_users


@app.middleware("http")
async def auth_gate(request, call_next):
    from urllib.parse import quote

    from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

    if not settings.auth_required:
        return await call_next(request)
    path = request.url.path
    if _is_public(path):
        return await call_next(request)

    from starlette.concurrency import run_in_threadpool

    # YONDER-178: the lookup is blocking DB I/O — run it in a worker thread.
    # Done on the event loop, a drained pool froze the loop for the whole
    # checkout timeout, which also stopped finished requests from returning
    # their connections: the server never recovered, /health included.
    user, no_users = await run_in_threadpool(_resolve_for_gate, request)
    is_api = path.startswith("/api/")
    if user is None:
        if is_api:
            return JSONResponse({"detail": "authentication required"}, status_code=401)
        # First-run: nobody exists yet → send humans to create the first admin.
        if request.headers.get("hx-request"):
            # htmx would follow a 303 and swap the whole login page into the
            # target, so send the browser there itself, coming back to the page
            # the person was on (login's _safe_next keeps it local). YONDER-292.
            from urllib.parse import urlsplit
            here = urlsplit(request.headers.get("hx-current-url", ""))
            back = (here.path + (f"?{here.query}" if here.query else "")) or path
            to = "/setup" if no_users else f"/login?next={quote(back)}"
            return HTMLResponse("", status_code=401, headers={"HX-Redirect": to})
        if no_users:
            return RedirectResponse("/setup", status_code=303)
        return RedirectResponse(f"/login?next={quote(path)}", status_code=303)
    if path.startswith(_ADMIN_PREFIX) and not user.is_admin:
        msg = "admin only"
        return (JSONResponse({"detail": msg}, status_code=403) if is_api
                else HTMLResponse(f"<h1>403 — {msg}</h1>", status_code=403))
    # D-242: an account waiting to be deleted is locked. On the web it reaches one
    # page (the due date, cancel, and the export); everything else leads there.
    # Before the email and sharing questions, which a leaving account isn't asked.
    if _authn.deletion_pending(user):
        if not _authn.locked_out(user, path):
            request.state.user = user
            return await call_next(request)
        if is_api:
            return JSONResponse({"detail": _authn.DELETION_PENDING, "deletion_pending": True},
                                status_code=403)
        if request.headers.get("hx-request"):
            return HTMLResponse("", status_code=403, headers={"HX-Redirect": "/account/delete"})
        return RedirectResponse("/account/delete", status_code=303)
    # D-220: a local account without an email adds one first, at every visit
    # until it has. Browser only, like the sharing question below.
    from app.authn import needs_email
    if (not is_api and needs_email(user)
            and not path.startswith(("/account/email-required", "/logout"))):
        return RedirectResponse(f"/account/email-required?next={quote(path)}", status_code=303)
    # 4.1: a self-registered/SSO-provisioned user first chooses whether to share
    # their data with admins. Browser only — the JSON API is never redirected.
    if (not is_api and getattr(user, "sharing_prompt", False)
            and not path.startswith(("/account/sharing", "/logout"))):
        return RedirectResponse(f"/account/sharing?next={quote(path)}", status_code=303)
    request.state.user = user
    return await call_next(request)

# --- Cross-site request guard (YONDER-293) -------------------------------
# The session cookie is SameSite=Lax, which stops other SITES from riding on it
# but not another host on the same site (any app on a sibling subdomain of a
# self-hoster's domain). A browser names the page a request came from in Origin,
# so a state-changing request whose Origin isn't this server is refused. A
# request with no Origin (scripts, the iOS app, add-ons) or with its own
# Authorization header carries no ambient credential to abuse, and the machine
# endpoints (/ingest, /mcp, /oauth/token, …) authenticate every call themselves.
# The API takes the session cookie as well as a token, so it is guarded like a page.
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _foreign_origin(request) -> bool:
    from urllib.parse import urlsplit

    from app.authn import is_machine_path
    if request.method not in _UNSAFE_METHODS:
        return False
    path = request.url.path
    if path.startswith("/ingest") or (is_machine_path(path) and not path.startswith("/api/")):
        return False
    if request.headers.get("authorization"):
        return False
    origin = request.headers.get("origin")
    if not origin:
        return False
    if origin == "null":                  # sandboxed frames, opaque redirects
        return True
    own = {request.headers.get("host", "").lower()}
    if settings.public_base_url:
        own.add(urlsplit(settings.public_base_url).netloc.lower())
    return urlsplit(origin).netloc.lower() not in own


# --- Baseline security headers (YONDER-293) -------------------------------
# No page is ever framed (the consent screen above all: a framed "Allow" is
# clickjacking, and SameSite=Lax still sends the cookie to a frame on a sibling
# subdomain). Responses keep their declared types, and links out don't carry
# this server's address or paths (same-origin referrers only).
_SECURITY_HEADERS = {"X-Frame-Options": "DENY",
                     "X-Content-Type-Options": "nosniff",
                     "Referrer-Policy": "same-origin"}
# Everything the pages use is served from here: no outside scripts, styles,
# fonts or frames. Scripts come only from this server's static files: no inline
# <script> blocks and no on*= handlers (YONDER-303; tests/test_csp.py keeps it
# that way), and never eval (htmx's eval features are off). Styles may still be
# inline. No plugins, no <base> rewriting, and fetches only back to this server,
# so an injected script has nowhere to send data.
_CSP = ("default-src 'self'; script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "font-src 'self' data:; media-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; frame-src 'none'; "
        "worker-src 'self'; manifest-src 'self'; frame-ancestors 'none'")
# SQLAdmin's own templates (in the installed package) carry inline scripts, so
# /admin alone keeps 'unsafe-inline' for scripts. It's admin-only and behind
# sign-in; overriding the package's templates would have to be redone on every
# SQLAdmin upgrade (owner's choice, 2026-11-07).
_CSP_ADMIN = _CSP.replace("script-src 'self'", "script-src 'self' 'unsafe-inline'")


def _csp_for(path: str) -> str:
    return _CSP_ADMIN if path == "/admin" or path.startswith("/admin/") else _CSP


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    for k, v in _SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    csp = response.headers.get("Content-Security-Policy")
    if csp is None:
        response.headers["Content-Security-Policy"] = _csp_for(request.url.path)
    elif "frame-ancestors" not in csp:              # e.g. a download's own `sandbox`
        response.headers["Content-Security-Policy"] = csp + "; frame-ancestors 'none'"
    # Over https (the proxy says so), browsers should never fall back to http
    # here. No includeSubDomains: a home network's other hosts may be http only.
    if request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response


@app.middleware("http")
async def same_origin_writes(request, call_next):
    if _foreign_origin(request):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "cross-site request refused"}, status_code=403)
    return await call_next(request)


# --- Request size cap (YONDER-293) ---------------------------------------
# Nothing bounded a request body before: any signed-in client could stream
# gigabytes into a form parse or a JSON body. A declared Content-Length over
# the cap is refused at once; a chunked body is cut off once it passes it.
from app import import_store  # noqa: E402


class _BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        limit = settings.max_request_mb * 1024 * 1024
        if scope["type"] == "http" and scope["path"] in import_store.UPLOAD_PATHS:
            # An import has its own limit, larger or smaller (SPEC-13 §7.7), plus
            # room for the form around it. The route counts the file itself.
            limit = (settings.import_max_mb + 1) * 1024 * 1024
        if scope["type"] != "http" or not limit:
            return await self.app(scope, receive, send)
        declared = dict(scope.get("headers") or []).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            body = b'{"detail":"request too large"}'
            await send({"type": "http.response.start", "status": 413,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        seen = 0

        async def limited():
            nonlocal seen
            if seen > limit:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                seen += len(message.get("body", b""))
                if seen > limit:                     # the app sees the client go away
                    return {"type": "http.disconnect"}
            return message
        return await self.app(scope, limited, send)


app.add_middleware(_BodyLimit)


# Requests currently inside the app (YONDER-178). Only touched on the event
# loop, so a plain int needs no lock.
_inflight = 0
_SHED_EXEMPT_PREFIX = ("/review/static", "/trips/static", "/brand/")


@app.middleware("http")
async def shed_load(request, call_next):
    """Answer 503 straight away once too many requests are in flight, rather
    than queueing work nobody may be waiting for. /health and static files are
    exempt. Registered after auth_gate, so it runs first (outermost)."""
    global _inflight
    limit = settings.max_inflight_requests
    path = request.url.path
    if not limit or path == "/health" or path.startswith(_SHED_EXEMPT_PREFIX):
        return await call_next(request)
    if _inflight >= limit:
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "server busy, retry shortly"}, status_code=503,
                            headers={"Retry-After": "2"})
    _inflight += 1
    try:
        return await call_next(request)
    finally:
        _inflight -= 1


@app.middleware("http")
async def demo_guard(request, call_next):
    """D-198 (YONDER-181): on a demo server, closed surfaces (MCP, OAuth, SSO,
    registration, admin, …) answer 404 and every write other than signing in or
    out is refused. Registered after shed_load, so it runs first (outermost):
    nothing behind it ever sees a demo write."""
    from app import demo
    if not demo.enabled():
        return await call_next(request)
    path = request.url.path
    if demo.is_closed(path):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "not available on the demo server"}, status_code=404)
    if demo.refuses(request.method, path):
        return demo.refusal(request)
    return await call_next(request)


from app.link_routes import guard as _link_guard  # noqa: E402

app.middleware("http")(_link_guard)             # SPEC-14 §5.2; outermost, so it sees every answer


# Review queue (D-18 / OQ-07): server-rendered, reached only via the internal
# Traefik router — the public router exposes /ingest and nothing else.
from fastapi.staticfiles import StaticFiles  # noqa: E402

from app.capture import router as capture_router  # noqa: E402
from app.dashboard import router as dashboard_router  # noqa: E402
from app.journal_web import router as journal_router  # noqa: E402
from app.places_map_web import router as places_map_router  # noqa: E402
from app.places_web import router as places_router  # noqa: E402
from app.review.home import router as home_router  # noqa: E402
from app.review.routes import inbox_router  # noqa: E402
from app.review.routes import router as review_router  # noqa: E402
from app.trips.routes import router as trips_router  # noqa: E402
from app.trips.link_routes import router as trip_links_router  # noqa: E402
from app.trips.linked_routes import router as linked_trips_router  # noqa: E402
from app.trips.file_routes import router as trip_file_router  # noqa: E402
from app.trips.packing_settings import router as packing_settings_router  # noqa: E402
from app.trips.costs import router as costs_router  # noqa: E402

app.include_router(review_router)
app.include_router(inbox_router)          # D-200: /inbox
app.include_router(home_router)
app.include_router(capture_router)
# Before trips_router, so /{trip_id}/… patterns never meet the settings paths.
app.include_router(packing_settings_router)
app.include_router(trip_links_router)
app.include_router(linked_trips_router)       # SPEC-14 §6: /trips/join and the copies
app.include_router(trip_file_router)      # /trips/import
app.include_router(trips_router)
app.include_router(costs_router)
app.include_router(journal_router)
# The Map lens first: places_router has a GET /places/{place_id} catch-all (D-218).
app.include_router(places_map_router)
app.include_router(places_router)
# Root ("/") is the dashboard — registered last so it never shadows a router
# above that also owns "/" behaviour; there is none today, but this keeps the
# one true landing route obvious to find.
app.include_router(dashboard_router)
# Remote MCP (YONDER-108): MCP Streamable HTTP at exactly /mcp (a Mount would
# 307 /mcp → /mcp/, which connectors don't follow for POST). Bearer-only.
from starlette.routing import Route  # noqa: E402

from app import mcp_server  # noqa: E402

app.router.routes.append(Route("/mcp", endpoint=mcp_server.endpoint,
                               methods=["GET", "POST", "DELETE"]))
app.mount("/review/static",
          StaticFiles(directory=str(Path(__file__).parent / "review" / "static")),
          name="review-static")
app.mount("/trips/static",
          StaticFiles(directory=str(Path(__file__).parent / "trips" / "static")),
          name="trips-static")

@app.middleware("http")
async def _revalidate_static(request, call_next):
    """Static files revalidate (ETag) on every load instead of living on heuristic
    freshness, so a deploy reaches browsers even where a page links an unversioned URL."""
    resp = await call_next(request)
    if request.url.path.startswith(("/review/static/", "/trips/static/", "/brand/tokens/", "/brand/fonts/",
                                    "/brand/themes/")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


# Brand assets straight from the design system (design/, PR #77): logos and
# icons are served as-is so the app never carries its own copies.
_DESIGN = Path(__file__).parent.parent / "design"
if (_DESIGN / "logo").is_dir():
    app.mount("/brand/logo", StaticFiles(directory=str(_DESIGN / "logo")), name="brand-logo")
    app.mount("/brand/icons", StaticFiles(directory=str(_DESIGN / "icons")), name="brand-icons")
if (_DESIGN / "tokens").is_dir():     # D-161: the design tokens are the palette's source
    app.mount("/brand/tokens", StaticFiles(directory=str(_DESIGN / "tokens")), name="brand-tokens")
if (_DESIGN / "fonts").is_dir():      # self-hosted brand fonts (no third-party CDN)
    app.mount("/brand/fonts", StaticFiles(directory=str(_DESIGN / "fonts")), name="brand-fonts")
if (_DESIGN / "themes").is_dir():     # D-239: travel themes' scene SVGs, for the apps
    app.mount("/brand/themes", StaticFiles(directory=str(_DESIGN / "themes")), name="brand-themes")
if (_DESIGN / "audio").is_dir():
    app.mount("/brand/audio", StaticFiles(directory=str(_DESIGN / "audio")), name="brand-audio")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    from fastapi.responses import FileResponse, Response
    ico = _DESIGN / "icons" / "favicon.ico"
    return FileResponse(ico, media_type="image/x-icon") if ico.is_file() else Response(status_code=404)


def seed_rule_settings(session) -> None:
    """D-25: registry is truth for WHICH rules exist; DB is truth for MODE.
    New rules appear as enforce; critical rules not enforcing log loudly."""
    existing = {r.rule_id: r for r in session.query(RuleSetting).all()}
    for rule_id, rule in rules_module.RULES.items():
        if rule_id not in existing:
            session.add(RuleSetting(rule_id=rule_id, mode="enforce"))
    stale = set(existing) - set(rules_module.RULES)
    for rule_id in stale:
        log.warning("rule_settings row %s has no registry entry (renamed rule?)",
                    rule_id)
    session.commit()
    for rule_id, row in existing.items():
        if rule_id in rules_module.RULES and rules_module.RULES[rule_id].critical \
                and row.mode != "enforce":
            log.warning("CRITICAL rule %s is %s — this rule encodes a past "
                        "real-world failure (see RULES.md)", rule_id, row.mode)


def load_enablement(session) -> dict[str, str]:
    """The map rules.check_item/check_batch consume."""
    return {r.rule_id: r.mode for r in session.query(RuleSetting).all()
            if r.rule_id in rules_module.RULES}


def ownerless_counts(session) -> dict[str, int]:
    """Rows with no owner, per table. With sign-in on these are drift (only
    admins can see them — YONDER-186); with it off they're normal."""
    from app.models import IngestBatch, JournalEntry, TravelItem, Trip
    return {name: n for name, n in (
        ("trips", session.query(Trip).filter(Trip.owner_id.is_(None)).count()),
        ("captures", session.query(TravelItem).filter(TravelItem.owner_id.is_(None)).count()),
        ("batches", session.query(IngestBatch).filter(IngestBatch.user_id.is_(None)).count()),
        ("journal", session.query(JournalEntry).filter(JournalEntry.owner_id.is_(None)).count()),
    ) if n}


def _warn_risky_auth_config() -> None:
    """Say so at start-up when the auth settings leave a server exposed
    (YONDER-293). Warnings, not refusals: a LAN-only install may mean it."""
    from app import linked_trips, trip_links
    if settings.links_join and not linked_trips.joining():
        log.warning("TX_LINKS_JOIN is on but nobody here can join a trip on another server: "
                    "that needs TX_AUTH_REQUIRED on and TX_SECRETS_KEY (or TX_SECRETS_KEYS), "
                    "and never works on a demo server.")
    if settings.links_host and not trip_links.hosting():
        log.warning("TX_LINKS_HOST is on but trips can't be shared with other servers: that "
                    "needs TX_AUTH_REQUIRED on and TX_PUBLIC_BASE_URL starting with https://, "
                    "and never works on a demo server.")
    if not settings.auth_required:
        log.warning("TX_AUTH_REQUIRED is off: anyone who can reach this server can use it "
                    "without signing in. Turn it on for any server others can reach.")
        return
    if not settings.jwt_secret:
        log.error("TX_JWT_SECRET is unset: sessions use a key that changes on every restart. "
                  "Set it (openssl rand -base64 32).")
    if not settings.public_base_url:
        log.warning("TX_PUBLIC_BASE_URL is unset: password-reset links are built from the "
                    "request's Host header. Set it to this server's public address.")


def startup() -> None:
    from app import demo, storage
    # Before anything writes: a data path the app can't write fails here, with
    # the paths and the fix, not as a 500 on the first sign-in (YONDER-293).
    storage.check_startup()
    with SessionLocal() as session:
        if demo.enabled():
            demo.check_startup(session)     # D-198: raises, and the app doesn't start
        server_identity.server_id()         # D-284: made once, before anyone asks
        seed_rule_settings(session)
        from app import second_step
        second_step.startup(session)        # D-287: raises if it's required and can't work
        _warn_risky_auth_config()
        from app import ai
        ai.log_startup()                    # YONDER-354: on or off, and any config problem
        if settings.auth_required:
            try:
                drift = ownerless_counts(session)
                if drift:
                    log.warning("ownerless rows with sign-in on (visible to admins only; "
                                "assign an owner): %s", drift)
            except Exception:               # pragma: no cover
                log.exception("ownerless-row check failed")
        try:
            # SPEC-8 D-150: move the deprecated server-wide AirTrail/AdventureLog
            # settings into the deployment owner's own connections, once.
            from app.integrations import seed_from_env
            seed_from_env(session)
        except Exception:                   # pragma: no cover
            log.exception("connection migration failed; integrations stay as they were")
        try:
            # D-194 / D-223: the apps' built-in OAuth clients, on every server.
            from app.oauth import ensure_app_client
            ensure_app_client(session)
        except Exception:                   # pragma: no cover
            log.exception("app OAuth client seed failed; the app can still use passwords")
        try:
            from planning.catalog import seed_catalog
            seed_catalog(session)
        except Exception:                   # pragma: no cover
            log.exception("packing catalog seed failed; Planning may be empty")
        try:
            from discover import langdata
            langdata.seed_phrasebook_rows(session)
            langdata.seed_regional_rows(session)
        except Exception:                   # pragma: no cover
            log.exception("language data seed failed; discovery uses JSON fallback")
    if demo.enabled():
        # D-198: no background work on a demo server (no mail, no purges, no
        # alerts). Only the nightly roll-forward of the sample trips runs.
        _start_demo_jobs()
        _mount_admin()
        return
    try:
        # Email-forward capture (D-190): poll the admin's mailbox, if configured.
        from app import inbox
        inbox.start(SessionLocal)
    except Exception:                       # pragma: no cover
        log.exception("inbox poller failed to start; email forward is off")
    try:
        # SPEC-8 D-196: the daily retention sweep (files, raw captures, mailbox).
        from app import retention
        retention.start(SessionLocal)
    except Exception:                       # pragma: no cover
        log.exception("retention job failed to start; nothing is removed until it does")
    try:
        # SPEC-14 §6.3: keep the copies of trips on other servers up to date.
        from app import linked_trips
        linked_trips.start(SessionLocal)
    except Exception:                       # pragma: no cover
        log.exception("linked trips are refreshed only when they are opened")
    try:
        # YONDER-253 (D-197): the health monitor behind admin notifications.
        from app.notify import monitor
        monitor.start()
    except Exception:                       # pragma: no cover
        log.exception("health monitor failed to start; admins get no alerts until it does")
    try:
        # One-time data steps after an upgrade, e.g. map-pin addresses (D-233).
        from app import upgrade
        upgrade.start(SessionLocal)
    except Exception:                       # pragma: no cover
        log.exception("upgrade steps failed to start; they run at the next start")
    _mount_admin()


def _mount_admin() -> None:
    try:
        from app.admin import mount_admin
        mount_admin(app, engine)
    except Exception:                       # pragma: no cover
        log.exception("SQLAdmin failed to mount; API still serving")


def _start_demo_jobs() -> None:
    """D-198: seed the sample trips if they're missing, then keep them current
    (app/demo_seed.py: at startup, then 03:00 daily)."""
    from app import demo_seed
    demo_seed.start(SessionLocal)


@app.get("/health")
async def health():
    # async + no DB on purpose (YONDER-178): answers on the event loop, so it
    # stays up even when every worker thread and pooled connection is busy.
    return {"status": "ok", "version": settings.app_version,
            "rules_registered": len(rules_module.RULES)}
