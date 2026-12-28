"""@brief HTTP server, password authentication, and SSE live feed.
@ingroup server

Standard library only, so the Raspberry Pi needs nothing installed beyond
`pyserial`:

@verbatim
    GET  /login, POST /login   password form; sets session cookie on success
    POST /logout               invalidates session cookie
    GET  /                     operator web page
    GET  /events               SSE feed: "meta" once, "state" on change,
                               and "sample" up to 50 Hz
    POST /api/<command>        one operator command, JSON object arguments
    GET  /files/<name>         download a capture (.csv or .meta.json)
    GET  /static/<name>        browser script and stylesheet
@endverbatim

The feed is Server-Sent Events rather than a WebSocket: to the server it is
one long HTTP response, which the standard library serves as it stands, and
the browser's `EventSource` reconnects on its own. Everything the browser sends
is an ordinary POST.

The password travels in the clear, like everything else on plain HTTP. That
was decided knowingly: the bench sits on a lab subnet, and the lock is there to
keep a stray browser off a power converter, not to stand up to someone
sniffing that subnet.
"""
import hashlib
import hmac
import json
import re
import secrets
import socket
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from gui.bench import meta

WEB = Path(__file__).with_name("web")
## Spelled out rather than guessed: on Windows `mimetypes` reads the
## registry, which can call a script text/plain -- and with nosniff set the
## browser then refuses to run it.
STATIC = {"app.js": "text/javascript", "app.css": "text/css"}
## Reachable without a session: the form, and what it is styled with.
PUBLIC = {"/login", "/static/app.css"}

COOKIE = "hess_session"
SESSION_S = 30 * 24 * 3600
PBKDF2_ROUNDS = 200_000
## A wrong password costs this long, which is all the brute-force protection a
## lab subnet needs.
FAILED_LOGIN_S = 1.0
## How long the feed may sit with nothing new before it says so anyway. The
## write is what finds a browser that has gone: TCP_USER_TIMEOUT below turns
## unacknowledged data into an error after ten seconds.
KEEPALIVE_S = 1.0
FILE_NAME = re.compile(r"^[\w.\-]+\.(csv|meta\.json)$")
MAX_BODY = 64 * 1024


# ----------------------------------------------------------------------
# the password
# ----------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt,
                                 PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt.hex()}${digest.hex()}"


def check_password(password: str, record: str) -> bool:
    try:
        _scheme, rounds, salt, digest = record.strip().split("$")
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode(),
                                        bytes.fromhex(salt), int(rounds))
    except ValueError:
        return False
    return hmac.compare_digest(candidate.hex(), digest)


class Sessions:
    """Tokens handed out at login. In memory: a restart logs everyone out."""

    def __init__(self):
        self._lock = threading.Lock()
        self._expiry = {}

    def new(self) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._expiry[token] = time.time() + SESSION_S
        return token

    def valid(self, token) -> bool:
        with self._lock:
            return bool(token) and self._expiry.get(token, 0) > time.time()

    def drop(self, token):
        with self._lock:
            self._expiry.pop(token, None)


# ----------------------------------------------------------------------
# the live feed
# ----------------------------------------------------------------------
def _event(name, payload) -> bytes:
    data = json.dumps(payload, separators=(",", ":"), allow_nan=False)
    return f"event: {name}\ndata: {data}\n\n".encode()


class _Feed:
    """One browser's queue. States collapse to the newest; samples are lossy.

    A browser that falls behind loses old samples, never the newest state:
    the state says what the bench *is*, and a stale one would be a lie.
    """

    def __init__(self):
        self._cv = threading.Condition()
        self._state = None
        self._samples = deque(maxlen=100)

    def put(self, name, message):
        with self._cv:
            if name == "state":
                self._state = message
            else:
                self._samples.append(message)
            self._cv.notify()

    def take(self, timeout) -> bytes:
        with self._cv:
            if self._state is None and not self._samples:
                self._cv.wait(timeout)
            out = [self._state] if self._state is not None else []
            out.extend(self._samples)
            self._state = None
            self._samples.clear()
        return b"".join(out)


class Hub:
    """Fans every event out to every open feed. Safe from any thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._feeds = set()

    def publish(self, name, payload):
        message = _event(name, payload)
        with self._lock:
            feeds = list(self._feeds)
        for feed in feeds:
            feed.put(name, message)

    def join(self) -> _Feed:
        feed = _Feed()
        with self._lock:
            self._feeds.add(feed)
        return feed

    def leave(self, feed):
        with self._lock:
            self._feeds.discard(feed)


# ----------------------------------------------------------------------
# requests
# ----------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "hess-gui"

    # -- helpers -------------------------------------------------------
    @property
    def app(self):
        return self.server.app

    def _token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE:
                return value
        return None

    def _authed(self) -> bool:
        return self.app.sessions.valid(self._token())

    def _send(self, code, body=b"", kind="text/plain; charset=utf-8",
              headers=()):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                         "frame-ancestors 'none'")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, where, headers=()):
        self._send(303, headers=(("Location", where),) + tuple(headers))

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("request too large")
        return self.rfile.read(length)

    def log_request(self, code="-", size="-"):
        if str(code)[:1] in "45":
            super().log_request(code, size)

    # -- routes --------------------------------------------------------
    def do_GET(self):
        path = urlsplit(self.path).path
        if path not in PUBLIC and not self._authed():
            if path == "/":
                return self._redirect("/login")
            return self._send(401, b"log in first")

        if path == "/login":
            page = (WEB / "login.html").read_text(encoding="utf-8")
            if "failed" in urlsplit(self.path).query:
                page = page.replace("<!--error-->",
                                    '<p class="login-error">Wrong password.</p>')
            return self._send(200, page.encode(), "text/html; charset=utf-8")
        if path == "/":
            return self._send(200, (WEB / "index.html").read_bytes(),
                              "text/html; charset=utf-8")
        if path.startswith("/static/") and path[8:] in STATIC:
            return self._send(200, (WEB / path[8:]).read_bytes(),
                              f"{STATIC[path[8:]]}; charset=utf-8")
        if path == "/events":
            return self._events()
        if path.startswith("/files/"):
            return self._download(path[7:])
        return self._send(404, b"not found")

    def do_POST(self):
        path = urlsplit(self.path).path
        # Read before anything is decided. Answering a body that was never read
        # and closing leaves it unread in the socket, which the system answers
        # with a reset -- and the browser then sees a dead connection instead of
        # the 401 or 415 it was sent.
        try:
            body = self._body()
        except ValueError as exc:
            return self._send(413, str(exc).encode())
        if path == "/login":
            fields = parse_qs(body.decode("utf-8", "replace"))
            password = fields.get("password", [""])[0]
            if not check_password(password, self.app.password):
                time.sleep(FAILED_LOGIN_S)
                return self._redirect("/login?failed")
            cookie = (f"{COOKIE}={self.app.sessions.new()}; HttpOnly; "
                      f"SameSite=Strict; Path=/; Max-Age={SESSION_S}")
            return self._redirect("/", (("Set-Cookie", cookie),))
        if path == "/logout":
            self.app.sessions.drop(self._token())
            return self._redirect("/login", (
                ("Set-Cookie", f"{COOKIE}=; Path=/; Max-Age=0"),))

        if not self._authed():
            return self._send(401, b"log in first")
        if path.startswith("/api/"):
            # JSON only. A cross-site form cannot send it without a CORS
            # preflight this server never answers, which, with the SameSite
            # cookie, is the CSRF protection.
            if not self.headers.get("Content-Type", "").startswith(
                    "application/json"):
                return self._send(415, b"JSON only")
            try:
                args = json.loads(body or b"{}")
                if not isinstance(args, dict):
                    raise ValueError("arguments must be an object")
            except ValueError as exc:
                return self._send(400, str(exc).encode())
            try:
                self.app.bench.command(path[5:], args)
            except Exception as exc:        # a bug, not a refusal
                self.log_error("command %s failed: %r", path[5:], exc)
                return self._send(500, str(exc).encode())
            return self._send(204)
        return self._send(404, b"not found")

    # -- the feed and the files ----------------------------------------
    def _events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        sock = self.connection
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, "TCP_USER_TIMEOUT"):     # Linux, so the Pi
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT,
                            10_000)
        sock.settimeout(15)

        bench = self.app.bench
        feed = self.app.hub.join()
        bench.viewer_joined()
        try:
            self.wfile.write(_event("meta", meta()))
            feed.put("state", _event("state", bench.loop.call(bench.view)))
            while not self.app.closing.is_set():
                self.wfile.write(feed.take(KEEPALIVE_S) or b": \n\n")
                self.wfile.flush()
        except OSError:
            pass                    # the browser went away
        finally:
            self.app.hub.leave(feed)
            bench.viewer_left()

    def _download(self, name):
        path = self.app.bench.captures / name
        if not FILE_NAME.match(name) or not path.is_file():
            return self._send(404, b"no such capture")
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "text/csv" if name.endswith(".csv")
                         else "application/json")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition",
                         f'attachment; filename="{name}"')
        self.end_headers()
        with open(path, "rb") as handle:
            while chunk := handle.read(1 << 16):
                self.wfile.write(chunk)


class App:
    """What the request handlers share."""

    def __init__(self, bench, hub, password_record):
        self.bench = bench
        self.hub = hub
        self.password = password_record
        self.sessions = Sessions()
        self.closing = threading.Event()


def make_server(app, host="0.0.0.0", port=8080) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.app = app
    return server
