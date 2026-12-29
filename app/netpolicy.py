"""Outbound URL safety for user-supplied integration URLs (SPEC-8 D-152,
YONDER-192).

A per-user connection makes the server fetch a URL a user typed, which is a
server-side request forgery risk. The policy:

- `https` only, no credentials in the URL.
- The host must resolve to public addresses only: loopback, private (RFC 1918,
  ULA), link-local (which covers cloud metadata), CGNAT, multicast and reserved
  ranges are refused.
- Checked again **at connect time** by the guarded opener, which connects to the
  address it just vetted (DNS rebinding can't swap it afterwards).
- Redirects are never followed: urllib would carry the credential header to the
  new host.
- Connect/read timeouts come from the caller; `MAX_RESPONSE_BYTES` caps a body.
  A timeout is per read, so a server that sends one byte at a time never meets it:
  a caller that talks to a server nobody here chose adds a `Deadline`, which covers
  the look-up of the name and every address tried as well.
- **Admin allowlist** (`TX_INTEGRATION_ALLOWED_HOSTS`, comma-separated host or
  host:port): those hosts may be private and may use plain http — e.g. the home
  AirTrail at `http://airtrail:3000`. The hosts of the deprecated server-wide
  TX_AIRTRAIL_URL / TX_ADVENTURELOG_URL are trusted too while their credential is
  set, since the operator configured them (D-150 migration).

Errors are short and safe to show a user; they never include a response body.

**Public fetches** (`public_opener`, YONDER-293) are the other kind: a page a
person asked Run·dere to read (web capture, a Maps short link). No credential
rides along, so plain http is allowed and redirects are followed, but every hop
is vetted at connect time like the guarded opener's, the admin allowlist does
NOT apply (it's for integrations, never for reading someone's LAN), and a
redirect may only go to http(s).
"""
from __future__ import annotations

import http.client
import ipaddress
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

MAX_RESPONSE_BYTES = 20_000_000          # an AirTrail flight list for a heavy flyer fits


class BlockedURL(OSError):
    """The URL breaks the outbound policy. The message is user-safe. An OSError
    so that, raised at connect time, urllib and the adapters report it like any
    other connection failure."""


def _host_key(host: str, port: int | None) -> tuple[str, str]:
    h = (host or "").strip().lower().rstrip(".")
    return h, (f"{h}:{port}" if port else h)


def allowed_hosts() -> set[str]:
    from app.config import settings
    out = {h.strip().lower() for h in (settings.integration_allowed_hosts or "").split(",")
           if h.strip()}
    for url, cred in ((settings.airtrail_url, settings.airtrail_token),
                      (settings.adventurelog_url, settings.adventurelog_api_key)):
        if url and cred:
            parts = urlsplit(url)
            if parts.hostname:
                out.add(parts.hostname.lower())
                if parts.port:
                    out.add(f"{parts.hostname.lower()}:{parts.port}")
    return out


def is_allowlisted(host: str, port: int | None = None) -> bool:
    allow = allowed_hosts()
    h, hp = _host_key(host, port)
    return h in allow or hp in allow


_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def _public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in n for n in _NAT64):
            # NAT64 carries an IPv4 address in its low 32 bits, and Python calls
            # the prefix global: judge the address it really reaches.
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback
                                 or ip.is_link_local or ip.is_private
                                 # fec0::/10, the private range before fc00::/7
                                 or (ip.version == 6 and ip.is_site_local))


def _resolve(host: str, port: int) -> list[tuple]:
    try:
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise BlockedURL(f"{host} doesn't resolve") from None


MAX_ADDRESSES = 4                        # tried under a Deadline; a name can have hundreds
_lookups = threading.BoundedSemaphore(16)    # under a Deadline, those given up on included


def _resolve_by(host: str, port: int, deadline: "Deadline") -> list[tuple]:
    """`_resolve`, waited for until the deadline. A look-up can't be stopped, so it runs
    in a thread of its own, which ends when the system's resolver gives up."""
    if not _lookups.acquire(timeout=deadline.left()):
        raise TimeoutError(f"looking up {host} took too long")
    came, done = [], threading.Event()

    def run():
        try:
            came.append(_resolve(host, port))
        except Exception as ex:
            came.append(ex)
        finally:
            _lookups.release()
            done.set()
    threading.Thread(target=run, name="lookup", daemon=True).start()
    if not done.wait(deadline.left()):
        raise TimeoutError(f"looking up {host} took too long")
    if isinstance(came[0], Exception):
        raise came[0]
    return came[0]


def vetted_addresses(host: str, port: int, *, public_only: bool = False,
                     deadline: "Deadline | None" = None) -> list[tuple]:
    """getaddrinfo results for host:port, all of them public, or BlockedURL.
    An allowlisted host skips the address check, except for a public fetch."""
    infos = _resolve(host, port) if deadline is None else _resolve_by(host, port, deadline)
    if not public_only and is_allowlisted(host, port):
        return infos
    for info in infos:
        if not _public(ipaddress.ip_address(info[4][0])):
            raise BlockedURL(f"{host} is a private or local address; "
                             "an admin can allow it (TX_INTEGRATION_ALLOWED_HOSTS)")
    return infos


def check_url(url: str, *, resolve: bool = True) -> str:
    """The URL, normalised (no trailing slash), if the policy allows it."""
    raw = (url or "").strip()
    parts = urlsplit(raw)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise BlockedURL("enter a full URL, e.g. https://airtrail.example.com")
    if parts.username or parts.password:
        raise BlockedURL("put the token in its own field, not in the URL")
    if parts.query or parts.fragment:
        raise BlockedURL("the base URL can't have a query or fragment")
    try:
        port = parts.port
    except ValueError:
        raise BlockedURL("that port isn't valid") from None
    allow = is_allowlisted(parts.hostname, port)
    if parts.scheme != "https" and not allow:
        raise BlockedURL("use https (plain http is only for hosts an admin allows)")
    if resolve:
        vetted_addresses(parts.hostname, port or (443 if parts.scheme == "https" else 80))
    return raw.rstrip("/")


# ------------------------------------------------------------ guarded opener

def _connect(host: str, port: int, timeout, *, public_only: bool = False,
             deadline: "Deadline | None" = None) -> socket.socket:
    last: OSError | None = None
    addresses = vetted_addresses(host, port, public_only=public_only, deadline=deadline)
    timed = timeout is not None and timeout is not socket._GLOBAL_DEFAULT_TIMEOUT
    for family, socktype, proto, _, addr in (addresses if deadline is None
                                             else addresses[:MAX_ADDRESSES]):
        left = None if deadline is None else deadline.left()
        sock = socket.socket(family, socktype, proto)
        try:
            if left is not None:
                sock.settimeout(min(timeout, left) if timed else left)
            elif timed:
                sock.settimeout(timeout)
            sock.connect(addr)              # the address just vetted, not a re-lookup
            if left is not None and timed:
                sock.settimeout(timeout)    # from here on the deadline cuts it by itself
            return sock
        except OSError as err:
            sock.close()
            last = err
    raise last or OSError(f"can't connect to {host}")


class Deadline:
    """The end of a whole exchange, from looking up the name to the last byte:

        with Deadline(20) as end:
            guarded_opener(end).open(...)

    When the time is up the connection is shut, whatever it is waiting for, and the
    read in progress fails. `passed` tells that apart from the server hanging up."""

    def __init__(self, seconds: float):
        self.passed = False
        self._seconds, self._end = seconds, None
        self._lock, self._socks = threading.Lock(), []
        self._timer = threading.Timer(seconds, self._cut)
        self._timer.daemon = True

    def __enter__(self) -> "Deadline":
        self._end = time.monotonic() + self._seconds
        self._timer.start()
        return self

    def __exit__(self, *exc) -> None:
        self._timer.cancel()

    @property
    def connected(self) -> bool:
        """Was there ever a connection? Without one nothing was sent."""
        with self._lock:
            return bool(self._socks)

    def left(self) -> float:
        """Seconds until the end, or TimeoutError when there are none."""
        left = self._end - time.monotonic()
        if left <= 0:
            raise TimeoutError("the server took too long")
        return left

    def watch(self, sock: socket.socket) -> None:
        with self._lock:
            self._socks.append(sock)
            late = self.passed
        if late:
            self._shut(sock)

    def _cut(self) -> None:
        with self._lock:
            self.passed = True
            socks = list(self._socks)
        for sock in socks:
            self._shut(sock)

    @staticmethod
    def _shut(sock) -> None:
        try:
            # Not SSLSocket.shutdown, which drops the TLS state another thread is
            # reading with.
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass                             # closed already


class _GuardedHTTPConnection(http.client.HTTPConnection):
    deadline: Deadline | None = None

    def connect(self):
        if not is_allowlisted(self.host, self.port):
            raise BlockedURL("use https (plain http is only for hosts an admin allows)")
        self.sock = _connect(self.host, self.port, self.timeout, deadline=self.deadline)
        if self.deadline is not None:
            self.deadline.watch(self.sock)


class _GuardedHTTPSConnection(http.client.HTTPSConnection):
    deadline: Deadline | None = None

    def connect(self):
        sock = _connect(self.host, self.port, self.timeout, deadline=self.deadline)
        # The handshake reads from the other side too, so it is watched as well.
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host,
                                              do_handshake_on_connect=False)
        if self.deadline is not None:
            self.deadline.watch(self.sock)
        self.sock.do_handshake()


def _watched(cls, deadline: Deadline | None):
    return cls if deadline is None else type(cls.__name__, (cls,), {"deadline": deadline})


class _HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, deadline: Deadline | None = None):
        super().__init__()
        self._conn = _watched(_GuardedHTTPConnection, deadline)

    def http_open(self, req):
        return self.do_open(self._conn, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, deadline: Deadline | None = None, **kw):
        super().__init__(**kw)
        self._conn = _watched(_GuardedHTTPSConnection, deadline)

    def https_open(self, req):
        return self.do_open(self._conn, req, context=self._context)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A URLError, not an HTTPError: a 3xx status would read as success to
        # the adapters, which only treat >= 400 as a failure.
        raise urllib.error.URLError(f"the server redirected (HTTP {code}); "
                                    "redirects aren't followed")


class _PublicHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = _connect(self.host, self.port, self.timeout, public_only=True)


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        sock = _connect(self.host, self.port, self.timeout, public_only=True)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_PublicHTTPConnection, req)


class _PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_PublicHTTPSConnection, req, context=self._context)


class _WebRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a few redirects, to web addresses only. Each hop reconnects through
    the public handlers, so its address is vetted like the first one."""
    max_redirections = 5

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(newurl).scheme not in ("http", "https"):
            raise urllib.error.URLError("redirected to a non-web address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoFTP(urllib.request.FTPHandler):
    def ftp_open(self, req):
        raise BlockedURL("only web addresses are fetched")


class _NoFile(urllib.request.FileHandler):
    def file_open(self, req):
        raise BlockedURL("only web addresses are fetched")


def public_opener() -> urllib.request.OpenerDirector:
    """An opener for reading a page someone asked Run·dere to read: http(s) only,
    redirects followed with every hop vetted, public addresses only (no
    allowlist), no proxies from the environment. Callers cap what they read."""
    import ssl
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _PublicHTTPHandler(),
        _PublicHTTPSHandler(context=ssl.create_default_context()), _WebRedirect(),
        _NoFTP(), _NoFile())


def guarded_opener(deadline: Deadline | None = None) -> urllib.request.OpenerDirector:
    """An opener that enforces the policy on every connection: no proxies from
    the environment, vetted addresses only, no redirects."""
    import ssl
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _HTTPHandler(deadline),
        _HTTPSHandler(deadline, context=ssl.create_default_context()), _NoRedirect(),
        _NoFTP(), _NoFile())
