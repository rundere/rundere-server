"""Run·dere — asking another server for a trip it hosts (SPEC-14 §5.2, §7, D-272).

The other end of app/link_routes.py. Everything the host sends is hostile until this
module has rebuilt it:

- **Where a request goes** is `<the invitation's own address>/link/v1/…` and nothing
  else, through `netpolicy.guarded_opener` (D-152): vetted address, no redirects, https
  unless an admin allows that host (`TX_INTEGRATION_ALLOWED_HOSTS`). No answer can name
  another address to ask.
- **How much and how long**: the size is counted while reading and one deadline covers
  the whole exchange, looking up the name and connecting included, so an endless or a very slow answer ends. Nothing is parsed before
  it is complete.
- **What is kept**: `clean` builds a new document from the fields it knows. Unknown ones
  are dropped at any depth, then the rest must fit schemas/link/v1.

Errors are `HostError` with one of this server's own codes. What the host said is in
none of them, nor in a log line. No function here touches the database.
"""
from __future__ import annotations

import http.client
import ipaddress
import json
import re
import ssl
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

from app import archive_read, link_costs, link_payload, netpolicy
from app.expenses import CATEGORIES
from app.trip_links import MAX_ITEMS, MAX_TAGS, SECRET
from app.trip_outgoing import (FIELDS, MAX_LINE, MAX_LINES, MAX_STOPS, OTHER_LINK, TEXT_MAX,
                               TIMES, _HTTP, day, decode_road, moment, year_ok)

READ_TIMEOUT = 10                        # one read, in seconds
DEADLINE = 20                            # everything, from the look-up to the last byte
MAX_SMALL = 64 * 1024                    # any answer but the trip itself
MAX_AT_ONCE = 6                          # exchanges in progress, on the whole server
RETRY_MIN, RETRY_MAX = 60, 24 * 3600
ASKS_FOR = f"{link_payload.EDITING},{link_payload.COSTS}"

# Codes, for `linked_trips.last_error` and the pages. The words are the page's.
UNREACHABLE = "unreachable"              # no connection, or it broke
TIMEOUT = "timeout"
BLOCKED = "blocked"                      # the outbound policy refuses the address
CERTIFICATE = "certificate"              # https, with one this server doesn't trust
REDIRECT = "redirect"
PAUSED = "paused"                        # 404: the owner is away, or hosting is off
BUSY = "busy"                            # 429
LATER = "later"                          # 503, and it said when to come back
TOO_LARGE = "too_large"                  # 413, or more than this server accepts
FAILED = "failed"                        # any other status
BAD_ANSWER = "bad_answer"                # not a trip as schemas/link/v1 describes it
NEWER = "newer"                          # a protocol version this server doesn't speak
UNKNOWN = "unknown"                      # 401
ENDED = "ended"                          # 410
CROWDED = "crowded"                      # too many exchanges in progress here
# What a host says of a change it didn't make (§9, app/link_edits.py).
REFUSALS = {403: {"not_allowed"}, 409: {"stale", "missing", "reused"},
            422: {"invalid", "not_now", "full"}}


class HostError(Exception):
    """`sent`: the host may have had the request. False only where there was no connection to
    send it on."""

    def __init__(self, code: str, retry_after: int | None = None, *, sent: bool = True):
        super().__init__(code)
        self.code, self.retry_after, self.sent = code, retry_after, sent


@dataclass(frozen=True)
class Answer:
    status: int
    data: bytes
    etag: str | None = None


# --------------------------------------------------------------------------- the invitation
_NAME = re.compile(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?")


def parse_invitation(typed: str) -> tuple[str, str] | None:
    """(the host's address, the code) from `https://<host>/join#<code>`, or None. The
    address is rebuilt from its parts, so nothing else in the text goes anywhere."""
    raw = (typed or "").strip()
    if len(raw) > 600 or not raw.isascii() or not raw.isprintable():
        return None
    try:
        url = urlsplit(raw)
        host, port = (url.hostname or "").lower(), url.port
    except ValueError:
        return None
    if url.scheme.lower() not in ("https", "http") or "@" in url.netloc or url.query:
        return None
    if url.path != "/join" or not SECRET.fullmatch(url.fragment):
        return None
    if "%" in host:                              # a zone id ("fe80::1%eth0")
        return None
    if ":" in host:
        try:
            host = f"[{ipaddress.IPv6Address(host)}]"
        except ValueError:
            return None
    elif not _NAME.fullmatch(host):
        return None
    scheme = url.scheme.lower()
    default = 443 if scheme == "https" else 80
    return f"{scheme}://{host}" + (f":{port}" if port and port != default else ""), url.fragment


def host_name(host_url: str) -> str:
    """What a page calls the host: its address without the scheme."""
    return host_url.partition("://")[2]


# --------------------------------------------------------------------------- the exchange
_slots = threading.BoundedSemaphore(MAX_AT_ONCE)


@contextmanager
def _slot():
    """A slow host holds one of a few places, never every thread the app has."""
    if not _slots.acquire(timeout=2):
        raise HostError(CROWDED)
    try:
        yield
    finally:
        _slots.release()


def _read(resp, limit: int) -> bytes:
    """The body, given up as soon as it is over the limit. A compressed one would hide
    its size, and none was asked for."""
    if (resp.headers.get("Content-Encoding") or "identity").strip().lower() != "identity":
        raise HostError(BAD_ANSWER)
    got = bytearray()
    while chunk := resp.read1(65536):
        got += chunk
        if len(got) > limit:
            raise HostError(TOO_LARGE)
    if resp.length:                              # it promised more and hung up
        raise HostError(UNREACHABLE)
    return bytes(got)


_ETAG = re.compile(r'(W/)?"[!#-~]{1,100}"')


def _etag(headers) -> str | None:
    value = (headers.get("ETag") or "").strip()
    return value if _ETAG.fullmatch(value) else None


def _retry_after(headers) -> int | None:
    value = (headers.get("Retry-After") or "").strip()
    if not re.fullmatch(r"[0-9]{1,9}", value):
        return None
    return min(max(int(value), RETRY_MIN), RETRY_MAX)


def _ask(method: str, host_url: str, path: str, *, body: dict | None = None,
         credential: str | None = None, etag: str | None = None,
         limit: int = MAX_SMALL, refusals=()) -> Answer:
    """`refusals`: statuses whose body is an answer too."""
    headers = {"Accept": "application/json", "Accept-Encoding": "identity",
               "User-Agent": "Rundere-link/1", link_payload.ACCEPTS: ASKS_FOR}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    if credential is not None:
        headers["Authorization"] = f"Bearer {credential}"
    if etag is not None:
        headers["If-None-Match"] = etag
    with _slot(), netpolicy.Deadline(DEADLINE) as end:
        try:
            req = urllib.request.Request(host_url + path, data=data, headers=headers,
                                         method=method)
            with netpolicy.guarded_opener(end).open(req, timeout=READ_TIMEOUT) as resp:
                return _whole(resp, resp.status, limit, end)
        except urllib.error.HTTPError as ex:
            with ex:
                if ex.code not in refusals:
                    raise _status(ex) from None
                try:
                    return _whole(ex, ex.code, limit, end)
                except (OSError, http.client.HTTPException, ValueError) as broke:
                    raise HostError(_reason(broke, end)) from None
        except urllib.error.URLError as ex:
            raise _broke(ex.reason, end) from None
        except (OSError, http.client.HTTPException, ValueError) as ex:
            raise _broke(ex, end) from None


def _whole(resp, status: int, limit: int, end) -> Answer:
    got = Answer(status, _read(resp, limit), _etag(resp.headers))
    if end.passed:                               # cut off, which can look like the end
        raise HostError(TIMEOUT)
    return got


def _broke(why, end) -> HostError:
    code = _reason(why, end)
    return HostError(code, sent=end.connected and code != CERTIFICATE)


def _reason(why, end) -> str:
    if isinstance(why, netpolicy.BlockedURL):
        return BLOCKED
    if isinstance(why, ssl.SSLCertVerificationError):
        return CERTIFICATE
    if end.passed or isinstance(why, TimeoutError):
        return TIMEOUT
    if isinstance(why, str) and why.startswith("the server redirected"):
        return REDIRECT
    return UNREACHABLE


class _NotModified(HostError):
    pass


def _status(ex) -> HostError:
    code = ex.code
    if code == 304:
        return _NotModified("304")
    wait = _retry_after(ex.headers) if code in (429, 503) else None
    if code == 503 and wait:
        return HostError(LATER, wait)
    return HostError({401: UNKNOWN, 404: PAUSED, 410: ENDED, 413: TOO_LARGE,
                      429: BUSY}.get(code, FAILED), wait)


# A trip of 2,000 items that fills the 5 MB has fewer values than this, and what is
# parsed stays a few dozen times smaller than what brackets alone could ask for.
_JSON = archive_read.Limits(max_json=link_payload.MAX_BYTES + 1024, max_values=600_000)


def _object(data: bytes) -> dict:
    """The JSON object in an answer, by the checks an uploaded trip file gets (SPEC-13
    §7.6): no NaN, no repeated key, no string a database can't hold."""
    try:
        doc = archive_read.parse_json(data, _JSON)
    except archive_read.BadArchive as ex:
        raise HostError(TOO_LARGE if str(ex) == archive_read.TOO_BIG else BAD_ANSWER) from None
    if not isinstance(doc, dict):
        raise HostError(BAD_ANSWER)
    return doc


# --------------------------------------------------------------------------- what is asked
@dataclass(frozen=True)
class Invitation:
    server_id: str
    role: str
    details: bool
    trip_name: str
    start_date: str | None
    end_date: str | None
    invited_by: str | None = None


def preview(host_url: str, code: str) -> Invitation:
    """What an invitation is for. `PAUSED` (a 404) is every code that can't be used."""
    return _invitation(_ask("POST", host_url, "/link/v1/preview", body={"code": code}))


def join(host_url: str, code: str, credential: str, *, server_id: str, name: str | None,
         server: str | None) -> Invitation:
    """Trade the code for the credential. The same pair works again (§3)."""
    body = {"code": code, "credential": credential, "server_id": server_id}
    body |= {k: v for k, v in (("name", name), ("server", server)) if v}
    return _invitation(_ask("POST", host_url, "/link/v1/join", body=body))


def fetch(host_url: str, credential: str, etag: str | None = None) -> tuple[dict | None, str | None]:
    """(the trip as `clean` leaves it, its ETag), or (None, etag) when nothing changed."""
    try:
        got = _ask("GET", host_url, "/link/v1/trip", credential=credential, etag=etag,
                   limit=link_payload.MAX_BYTES)
    except _NotModified:
        if etag is None:
            raise HostError(BAD_ANSWER) from None
        return None, etag
    if got.status != 200:
        raise HostError(BAD_ANSWER)
    return clean(_object(got.data)), got.etag


@dataclass(frozen=True)
class Edited:
    """What the host made of a change: the item's reference when it took it, or else the
    code of its refusal, with the reference an id it had seen before was used for. `trip` is
    the trip as it is now, when the host sent it. `lost`: the same request was sent just
    before, and its answer never came."""
    ref: str | None
    refused: str | None
    trip: dict | None
    etag: str | None
    lost: bool = False


def edit(host_url: str, credential: str, change: dict) -> Edited:
    """Ask the host to change one item (§9). `change` fits schemas/link/v1/edit."""
    got = _ask("POST", host_url, "/link/v1/trip/edits", body=change, credential=credential,
               limit=link_payload.MAX_BYTES + 1024, refusals=REFUSALS)
    if got.status != 200 and got.status not in REFUSALS:
        raise HostError(BAD_ANSWER)
    doc = _object(got.data)
    _version(doc)
    trip = clean(_dict(doc["trip"])) if "trip" in doc else None
    if got.status == 200:
        if trip is None:
            raise HostError(BAD_ANSWER)
        return Edited(_match(_REF, doc.get("ref")), None, trip, got.etag)
    code = doc.get("code")
    if not isinstance(code, str) or code not in REFUSALS[got.status]:
        raise HostError(BAD_ANSWER)
    return Edited(_match(_REF, doc["ref"]) if "ref" in doc else None, code, trip, got.etag)


def leave(host_url: str, credential: str) -> None:
    _ask("DELETE", host_url, "/link/v1/trip", credential=credential)


# --------------------------------------------------------------------------- what is kept
# Characters that hide or reorder what is around them, or carry words nobody sees, on a
# page and in an agent's reading alike. What stays, because writing needs it: the joiners
# U+200C and U+200D (Persian, several Indian scripts, emoji of more than one part) and the
# variation selectors U+FE00 to U+FE0F (colour emoji, Mongolian, maths). What goes costs
# little: a rare form of a Chinese or Japanese character shows as its usual one, the flags
# of England, Scotland and Wales as a black flag, and a line of mixed directions falls back
# to the order its letters give it.
_UNSEEN = dict.fromkeys([
    0x061C, 0x200E, 0x200F,                      # direction marks
    *range(0x202A, 0x202F), *range(0x2066, 0x2070),  # direction embeddings, old format codes
    0x200B, *range(0x2060, 0x2065), 0xFEFF,      # no width, invisible operators
    0x00AD, 0x034F, 0x180E,                      # soft hyphen, joiners that show nothing
    0x115F, 0x1160, 0x3164, 0xFFA0,              # Hangul fillers: a name of nothing
    0x2028, 0x2029,                              # line ends that aren't "\n"
    *range(0xE0000, 0xE0080),                    # tags
    *range(0xE0100, 0xE01F0)])                   # the second set of variation selectors


def _text(value, limit: int, *, lines: bool = False) -> str | None:
    """Plain text, or None, without control characters. `_object` refused what can't be
    stored at all."""
    if not isinstance(value, str):
        return None
    value = value[:limit * 2].replace("\r\n", "\n")
    out = "".join(c if c >= " " and c != "\x7f" and not "\x80" <= c <= "\x9f"
                  else c if lines and c in "\n\t" else " " if c in "\n\t\r" else ""
                  for c in value.translate(_UNSEEN))
    return out.strip()[:limit].strip() or None


def _name(value, limit: int) -> str | None:
    text = _text(value, limit)
    return " ".join(text.split()) if text else None


def _dict(value) -> dict:
    if not isinstance(value, dict):
        raise HostError(BAD_ANSWER)
    return value


def _list(value, most: int) -> list:
    if not isinstance(value, list):
        raise HostError(BAD_ANSWER)
    if len(value) > most:
        raise HostError(TOO_LARGE)
    return value


def _match(pattern: str, value) -> str:
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise HostError(BAD_ANSWER)
    return value


_REF, _PERSON, _SERVER = r"[A-Za-z0-9_-]{1,64}", r"[0-9a-f]{32}", r"[A-Za-z0-9-]{1,36}"


def _version(doc: dict) -> None:
    if doc.get("version") != link_payload.VERSION or isinstance(doc.get("version"), bool):
        raise HostError(NEWER if isinstance(doc.get("version"), int) else BAD_ANSWER)


def _trip(trip: dict) -> dict:
    dates = {}
    for key in ("start_date", "end_date"):
        value = day(trip.get(key)) if isinstance(trip.get(key), str) else None
        dates[key] = value if year_ok(value) else None
    if dates["start_date"] and dates["end_date"] and dates["end_date"] < dates["start_date"]:
        dates["end_date"] = None
    return {"name": _name(trip.get("name"), 200) or "Trip", **dates}


def _invitation(got: Answer) -> Invitation:
    if got.status != 200:
        raise HostError(BAD_ANSWER)
    doc = _object(got.data)
    _version(doc)
    trip = _trip(_dict(doc.get("trip")))
    return Invitation(_match(_SERVER, doc.get("server_id")),
                      _match("viewer|traveller", doc.get("role")), doc.get("details") is True,
                      trip["name"], trip["start_date"], trip["end_date"],
                      _name(doc.get("invited_by"), 128))


def _values(kind: str, sent: dict) -> dict:
    """An item's fields: the ones its type has (app/trip_outgoing.py sorts them), each
    as the timeline stores it."""
    fields, out = FIELDS[kind], {}
    for key in fields.always + fields.booking + fields.notes:
        value = sent.get(key)
        if key in TIMES:
            value = moment(value) if isinstance(value, str) else None
            value = value if year_ok(value) else None
        else:
            value = _text(value, TEXT_MAX, lines=key in ("notes", "text"))
            if value and key == "mapLink" and not (_HTTP.match(value) and " " not in value):
                value = None
            elif value and key == "sourceLink" and OTHER_LINK.match(value):
                value = None
        if value:
            out[key] = value
    return out


def _number(value, low: float, high: float) -> float | int | None:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and low <= value <= high
    return value if ok else None


_WORD = re.compile(r"[a-z]{1,16}")


def _word(value) -> str | None:
    return value if isinstance(value, str) and _WORD.fullmatch(value) else None


class _Pins:
    """The pins and road lines, within what a page can draw (app/trip_outgoing.py)."""

    def __init__(self):
        self._road_left = MAX_LINES

    def geo(self, sent) -> dict | None:
        if not isinstance(sent, dict):
            return None
        points, sent_points = [], _list(sent.get("points", []), MAX_STOPS)
        for p in sent_points:
            p = _dict(p)
            lat, lon = _number(p.get("lat"), -90, 90), _number(p.get("lon"), -180, 180)
            if p.get("role") not in ("from", "to", "via", "place") or lat is None or lon is None:
                continue
            points.append({"role": p["role"], "label": _name(p.get("label"), 1000) or "",
                           "lat": lat, "lon": lon, "source": _word(p.get("source")) or "link",
                           "address": _name(p.get("address"), 1000)})
        if not points:
            return None
        whole = len(points) == len(sent_points)
        return {"points": points, "route": self._route(sent.get("route")) if whole else None,
                "complete": whole and sent.get("complete") is True}

    def _route(self, sent) -> dict | None:
        if not isinstance(sent, dict):
            return None
        line, minutes = sent.get("polyline"), _number(sent.get("duration_minutes"), 0, 1_000_000)
        road = decode_road(line) if isinstance(line, str) and len(line) <= 28_000 else None
        if not road or len(road) > min(MAX_LINE, self._road_left):
            line = None                          # the map joins the stops instead
        else:
            self._road_left -= len(road)
        return {"polyline": line, "distance_km": _number(sent.get("distance_km"), 0, 100_000),
                "duration_minutes": None if minutes is None else round(minutes),
                "provider": _word(sent.get("provider"))}


def _proposed(sent, people: set[str]) -> dict | None:
    """A proposed time as the timeline stores one: a date, or a local time to the minute."""
    if not isinstance(sent, dict):
        return None

    def at(value) -> str | None:
        value = moment(value) if isinstance(value, str) else None
        return value if value and len(value) in (10, 16) and year_ok(value) else None
    start, by = at(sent.get("start")), sent.get("by")
    return {"start": start, "end": at(sent.get("end")),
            "by": by if isinstance(by, str) and by in people else None,
            "suggested": sent.get("suggested") is True} if start else None


def _for_editing(item: dict, people: set[str]) -> dict:
    out, version = {"proposed": _proposed(item.get("proposed"), people)}, item.get("version")
    if isinstance(version, str) and re.fullmatch(_PERSON, version):
        out["version"] = version                 # without one it can be seen, not changed
    return out


def _costs(sent, people: set[str]) -> dict | None:
    """The costs in a host's document (D-298), or None when any of it isn't as the schema
    says: beside the host's balances, a list with holes in it would mislead. The trip is
    read without them."""
    def said(row: dict, *keys: str) -> dict:
        return {k: v.strip() if isinstance(v := row.get(k), str) else v for k in keys}

    def who(row: dict, key: str) -> dict:
        ref = row.get(key)
        return {key: ref if isinstance(ref, str) and ref in people else None}

    try:
        listed = [_dict(c) for c in _list(_dict(sent).get("list"), link_costs.MAX_LISTED)]
        shares = [_list(c.get("shares"), link_payload.MAX_PEOPLE) for c in listed]
        more = _number(sent.get("unlisted"), 0, 1_000_000)
        out = {
            **said(sent, "currency", "total"), "unlisted": None if more is None else int(more),
            "list": [{
                **said(c, "ref", "kind", "split", "amount", "currency", "rate", "converted"),
                "title": _name(c.get("title"), 200) or "",
                "date": on if year_ok(on := day(c.get("date"))) else None,
                "category": c.get("category") if c.get("category") in CATEGORIES else "other",
                **who(c, "paid_by"),
                "shares": [{**who(_dict(s), "person"), **said(s, "amount")} for s in theirs],
            } for c, theirs in zip(listed, shares, strict=True)],
            "balances": [{**who(_dict(b), "person"), **said(b, "paid", "share", "net")}
                         for b in _list(sent.get("balances"), link_costs.MAX_LINES)],
            "transfers": [{**who(_dict(t), "from"), **who(t, "to"), **said(t, "amount")}
                          for t in _list(sent.get("transfers"), link_costs.MAX_LINES)]}
    except HostError:
        return None
    # Someone twice in one list would be two rows with one id in the apps.
    for people_in in (out["balances"], *(c["shares"] for c in out["list"])):
        named = [row["person"] for row in people_in if row["person"]]
        if len(set(named)) < len(named):
            return None
    if (sum(map(len, shares)) > link_costs.MAX_SHARES or not link_payload.costs_fit(out)
            or len({c["ref"] for c in out["list"]}) < len(listed)
            or out["currency"] is None and (listed or out["unlisted"])):     # totals in what?
        return None
    return out


def clean(sent: dict) -> dict:
    """The document of schemas/link/v1 that is in what a host sent, or HostError.

    Built field by field: what isn't named here isn't kept, however deep it is. An item
    of a type this server doesn't know is left out, as an unknown field is. A reference
    that comes twice counts once, the first time."""
    _version(sent)
    trip = _dict(sent.get("trip"))
    out = {"version": link_payload.VERSION, "server_id": _match(_SERVER, sent.get("server_id")),
           "role": _match("viewer|traveller", sent.get("role")),
           "details": sent.get("details") is True,
           "trip": {"ref": _match(_REF, trip.get("ref")), **_trip(trip),
                    "cancelled": trip.get("cancelled") is True},
           "people": [], "timeline": []}
    editing = sent.get("editing") is True and out["role"] == "traveller"
    if editing:                                  # §4's third column, for §9
        out["editing"] = True
        out["trip"]["notes"] = _text(trip.get("notes"), TEXT_MAX, lines=True)
        out["trip"]["cancel_reason"] = _name(trip.get("cancel_reason"), 300)
    people: set[str] = set()
    you = False
    for p in _list(sent.get("people"), link_payload.MAX_PEOPLE):
        ref = _match(_PERSON, _dict(p).get("ref"))
        if ref in people:
            continue
        people.add(ref)
        mine = p.get("is_you") is True and not you
        you = you or mine
        out["people"].append({"ref": ref, "name": _name(p.get("name"), 128) or "Traveller",
                              "is_you": mine})
    pins, seen, tags = _Pins(), set(), 0
    for item in _list(sent.get("timeline"), MAX_ITEMS):
        ref, kind = _match(_REF, _dict(item).get("ref")), item.get("type")
        if ref in seen or not isinstance(kind, str) or kind not in FIELDS:
            continue
        seen.add(ref)
        sent_for = _list(item.get("for", []), link_payload.MAX_PEOPLE)
        tags += len(sent_for)
        if tags > MAX_TAGS:                      # each is a row to write (§4)
            raise HostError(TOO_LARGE)
        tagged = [r for r in sent_for if isinstance(r, str) and r in people]
        out["timeline"].append({
            "ref": ref, "type": kind, "cancelled": item.get("cancelled") is True,
            "cancel_reason": _name(item.get("cancel_reason"), 300),
            "values": _values(kind, _dict(item.get("values"))), "geo": pins.geo(item.get("geo")),
            "for": sorted(set(tagged)),
            **(_for_editing(item, people) if editing else {})})
    if editing and "costs" in sent and (found := _costs(sent["costs"], people)) is not None:
        out["costs"] = found
    try:
        link_payload.check(out)
    except link_payload.Refused:
        raise HostError(BAD_ANSWER) from None
    return out
