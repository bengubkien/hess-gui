"""The web front door: the password, the session, and what it lets through.

A real server on a loopback port, talked to with plain ``http.client`` so that
redirects are seen rather than followed. The pages themselves live in
``gui/web``; these tests only need the files to exist for the routes that serve
them.
"""
import http.client
import json
import threading
from urllib.parse import urlencode

import pytest

from gui import server as server_module
from gui.server import App, Hub, check_password, hash_password, make_server

from helpers import wait_until

PASSWORD = "correct horse"


# ----------------------------------------------------------------------
# the password
# ----------------------------------------------------------------------
def test_a_password_checks_against_its_own_hash_and_nothing_else():
    record = hash_password(PASSWORD)

    assert check_password(PASSWORD, record)
    assert not check_password("correct horse ", record)
    assert not check_password("", record)
    # Salted: the same password never leaves the same record, so a copy of the
    # file does not show who shares a password.
    assert hash_password(PASSWORD) != record
    # A garbled record is a refusal, not a crash in the login handler.
    assert not check_password(PASSWORD, "not a record")
    assert not check_password(PASSWORD, "")


# ----------------------------------------------------------------------
# a running server
# ----------------------------------------------------------------------
@pytest.fixture(scope="module")
def password_record():
    return hash_password(PASSWORD)


@pytest.fixture
def app(bench, password_record, monkeypatch):
    monkeypatch.setattr(server_module, "FAILED_LOGIN_S", 0)
    # How often the feed notices a browser that has gone.
    monkeypatch.setattr(server_module, "KEEPALIVE_S", 0.05)
    return App(bench, Hub(), password_record)


@pytest.fixture
def port(app):
    server = make_server(app, "127.0.0.1", 0)
    # A short poll interval, which is also how long shutdown() waits.
    thread = threading.Thread(target=server.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    yield server.server_address[1]
    app.closing.set()
    server.shutdown()
    server.server_close()


def fetch(port, method, path, body=None, headers=None):
    """One request, no redirects followed: ``(status, headers, body)``."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        return response.status, response, response.read()
    finally:
        connection.close()


def log_in(port, password=PASSWORD):
    return fetch(port, "POST", "/login", urlencode({"password": password}),
                 {"Content-Type": "application/x-www-form-urlencoded"})


@pytest.fixture
def cookie(port):
    """The session cookie a browser would send after a good login."""
    _status, response, _body = log_in(port)
    return response.getheader("Set-Cookie").split(";")[0]


def command(port, cookie, name, args, content_type="application/json"):
    body = args if isinstance(args, bytes) else json.dumps(args).encode()
    return fetch(port, "POST", f"/api/{name}", body,
                 {"Cookie": cookie, "Content-Type": content_type})


def page_exists(name):
    return (server_module.WEB / name).is_file()


# ----------------------------------------------------------------------
# who gets in
# ----------------------------------------------------------------------
def test_the_page_is_behind_the_login(port):
    status, response, _body = fetch(port, "GET", "/")
    assert status == 303
    assert response.getheader("Location") == "/login"


def test_a_command_without_a_session_is_refused(port, app):
    status, _response, _body = fetch(
        port, "POST", "/api/refresh_ports", b"{}",
        {"Content-Type": "application/json"})
    assert status == 401
    assert app.bench.status[0] != "Ports refreshed"

    status, _response, _body = fetch(port, "GET", "/events")
    assert status == 401


def test_a_wrong_password_goes_back_to_the_form(port):
    status, response, _body = log_in(port, "wrong")
    assert status == 303
    assert response.getheader("Location") == "/login?failed"
    assert response.getheader("Set-Cookie") is None


def test_the_right_password_hands_out_a_session_cookie(port):
    status, response, _body = log_in(port)
    assert status == 303
    assert response.getheader("Location") == "/"
    cookie = response.getheader("Set-Cookie")
    assert cookie.startswith(server_module.COOKIE + "=")
    # Kept out of scripts, and out of requests that start on another site.
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie


def test_a_made_up_session_is_not_a_session(port):
    status, _response, _body = fetch(
        port, "POST", "/api/refresh_ports", b"{}",
        {"Cookie": f"{server_module.COOKIE}=guess",
         "Content-Type": "application/json"})
    assert status == 401


def test_logging_out_ends_the_session(port, cookie):
    status, response, _body = fetch(port, "POST", "/logout",
                                    headers={"Cookie": cookie})
    assert status == 303 and response.getheader("Location") == "/login"

    status, _response, _body = command(port, cookie, "refresh_ports", {})
    assert status == 401


@pytest.mark.skipif(not page_exists("login.html"), reason="no login page yet")
def test_the_login_form_is_served_without_a_session(port):
    status, response, _body = fetch(port, "GET", "/login")
    assert status == 200
    assert response.getheader("Content-Type").startswith("text/html")


@pytest.mark.skipif(not page_exists("index.html"), reason="no page yet")
def test_the_page_is_served_to_a_logged_in_browser(port, cookie):
    status, response, body = fetch(port, "GET", "/", headers={"Cookie": cookie})
    assert status == 200
    assert response.getheader("Content-Type").startswith("text/html")
    assert body.lstrip().lower().startswith(b"<!doctype html")
    # Nothing but this origin: a page that pulled in a script from somewhere
    # else could drive a power converter.
    assert "default-src 'self'" in response.getheader("Content-Security-Policy")
    assert response.getheader("X-Content-Type-Options") == "nosniff"


# ----------------------------------------------------------------------
# commands
# ----------------------------------------------------------------------
def test_a_command_reaches_the_bench(port, cookie, app):
    status, _response, _body = command(port, cookie, "refresh_ports", {})
    assert status == 204
    assert app.bench.status[0] == "Ports refreshed"


def test_a_refusal_is_a_status_message_and_not_a_server_error(port, cookie, app):
    """The page is told by the status bar every browser shows, not by a code
    only the one that asked would see."""
    status, _response, _body = command(port, cookie, "x", {})
    assert status == 204
    assert app.bench.status[1] == "error"
    assert "unknown command" in app.bench.status[0]


def test_a_command_must_be_json(port, cookie):
    """The CSRF guard: a form posted from another site cannot send this type
    without a pre-flight request this server never answers."""
    status, _response, _body = command(
        port, cookie, "x", b"a=b", "application/x-www-form-urlencoded")
    assert status == 415


@pytest.mark.parametrize("body", [b"{not json", b"[1, 2]", b'"text"'])
def test_arguments_that_are_not_an_object_are_a_bad_request(port, cookie, body):
    status, _response, _body = command(port, cookie, "x", body)
    assert status == 400


# ----------------------------------------------------------------------
# captures
# ----------------------------------------------------------------------
def test_a_capture_downloads_and_nothing_else_does(port, cookie, app):
    folder = app.bench.captures
    (folder / "2026-01-01-00_00_00_000000.csv").write_bytes(b"Time [s]\n0.0\n")
    (folder / "2026-01-01-00_00_00_000000.meta.json").write_bytes(b"{}")
    (folder / "password").write_bytes(b"secret")

    status, response, body = fetch(port, "GET",
                                   "/files/2026-01-01-00_00_00_000000.csv",
                                   headers={"Cookie": cookie})
    assert status == 200 and body == b"Time [s]\n0.0\n"
    assert response.getheader("Content-Type") == "text/csv"
    assert "attachment" in response.getheader("Content-Disposition")

    status, response, _body = fetch(
        port, "GET", "/files/2026-01-01-00_00_00_000000.meta.json",
        headers={"Cookie": cookie})
    assert status == 200
    assert response.getheader("Content-Type") == "application/json"

    for path in ("/files/../password", "/files/notthere.csv",
                 "/files/password", "/files/..%2Fpassword"):
        status, _response, _body = fetch(port, "GET", path,
                                         headers={"Cookie": cookie})
        assert status == 404, path


def test_a_capture_is_not_served_to_a_stranger(port, app):
    (app.bench.captures / "run.csv").write_bytes(b"x")
    status, _response, _body = fetch(port, "GET", "/files/run.csv")
    assert status == 401


# ----------------------------------------------------------------------
# the live feed
# ----------------------------------------------------------------------
def test_the_feed_starts_with_the_tables_and_counts_its_viewers(port, cookie, app):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("GET", "/events", headers={"Cookie": cookie})
    response = connection.getresponse()
    try:
        assert response.status == 200
        assert response.getheader("Content-Type") == "text/event-stream"
        assert response.readline() == b"event: meta\n"
        assert response.readline().startswith(b"data: {")
        # The watchdog that opens the load's input depends on this count.
        wait_until(lambda: app.bench.loop.call(lambda: app.bench.viewers) == 1)
    finally:
        # The response owns the socket by now, so closing the connection alone
        # would leave the browser "there".
        response.close()
        connection.close()

    wait_until(lambda: app.bench.loop.call(lambda: app.bench.viewers) == 0)
