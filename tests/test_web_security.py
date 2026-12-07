"""The request gate of the operator console: plain functions first, then the middleware, then the app.

The vectors are the point of this file: every row is a request a browser, a
script or an attacker's page could send, with the answer the gate must give.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping
from typing import Any

import httpx2
import pytest

from conftest import make_lab
from labmux import Lab, Toolset
from labmux.errors import ConfigurationError, InvalidParametersError
from labmux.web import create_app, create_token
from labmux.web.security import (
    CONTENT_SECURITY_POLICY,
    IDENTITY_KEY,
    Authenticator,
    GateMiddleware,
    GatePolicy,
    Identity,
    Refusal,
    Session,
    SessionStore,
    SignInLimiter,
    authentication_required,
    check_request,
    request_headers,
    security_headers,
    session_cookie_header,
    validate_operator_name,
    validate_token,
)

pytestmark = pytest.mark.anyio

HOST = "127.0.0.1:8765"
ORIGIN = f"http://{HOST}"
TOKEN = "operator-token-0123456789abcdefghijklmnopqrstuv"
CLIENT_TOKEN = "client-token-0123456789abcdefghijklmnopqrstuvwx"
POLICY = GatePolicy.create([HOST, "localhost:8765"])
JSON = {"content-type": "application/json"}


class Clock:
    """Monotonic time that moves only when a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def status_of(outcome: object) -> int:
    return outcome.status if isinstance(outcome, Refusal) else 200


# -- steps 1 to 4: host, origin, fetch metadata, methods ------------------------------------------------

REQUEST_VECTORS: list[tuple[str, str, str, dict[str, str], int]] = [
    # (what, method, path, headers, expected status; 200 = passes the gate)
    ("plain navigation", "GET", "/", {"host": HOST}, 200),
    ("host is case-insensitive", "GET", "/", {"host": "LOCALHOST:8765"}, 200),
    ("second allowed name", "GET", "/", {"host": "localhost:8765"}, 200),
    ("missing host", "GET", "/", {}, 421),
    ("empty host", "GET", "/", {"host": ""}, 421),
    ("unspecified address", "GET", "/", {"host": "0.0.0.0:8765"}, 421),
    ("trailing dot", "GET", "/", {"host": "localhost.:8765"}, 421),
    ("wrong port", "GET", "/", {"host": "127.0.0.1:9999"}, 421),
    ("no port", "GET", "/", {"host": "127.0.0.1"}, 421),
    ("rebinding: attacker's name", "GET", "/api/status", {"host": "evil.example:8765"}, 421),
    ("host with userinfo", "GET", "/", {"host": f"x@{HOST}"}, 421),
    ("host with a space", "GET", "/", {"host": f"{HOST} evil.example"}, 421),
    ("ipv6 loopback not listed", "GET", "/", {"host": "[::1]:8765"}, 421),
    ("own origin", "POST", "/api/estop", {"host": HOST, "origin": ORIGIN, **JSON}, 200),
    (
        "origin is case-insensitive",
        "POST",
        "/api/estop",
        {"host": HOST, "origin": ORIGIN.upper(), **JSON},
        200,
    ),
    ("null origin", "POST", "/api/estop", {"host": HOST, "origin": "null", **JSON}, 403),
    ("other site", "POST", "/api/estop", {"host": HOST, "origin": "https://evil.example", **JSON}, 403),
    (
        "other local port",
        "POST",
        "/api/estop",
        {"host": HOST, "origin": "http://127.0.0.1:3000", **JSON},
        403,
    ),
    ("https origin on a plain console", "GET", "/", {"host": HOST, "origin": f"https://{HOST}"}, 403),
    ("origin with a path", "GET", "/", {"host": HOST, "origin": f"{ORIGIN}/"}, 403),
    ("origin of the other allowed name", "GET", "/", {"host": HOST, "origin": "http://localhost:8765"}, 403),
    ("origin prefix trick", "GET", "/", {"host": HOST, "origin": f"{ORIGIN}.evil.example"}, 403),
    ("empty origin", "GET", "/", {"host": HOST, "origin": ""}, 403),
    ("foreign origin on a GET", "GET", "/api/status", {"host": HOST, "origin": "https://evil.example"}, 403),
    ("same-origin fetch", "GET", "/api/status", {"host": HOST, "sec-fetch-site": "same-origin"}, 200),
    ("same-site is another port", "GET", "/api/status", {"host": HOST, "sec-fetch-site": "same-site"}, 403),
    ("cross-site fetch", "GET", "/api/status", {"host": HOST, "sec-fetch-site": "cross-site"}, 403),
    ("typed address of the API", "GET", "/api/status", {"host": HOST, "sec-fetch-site": "none"}, 403),
    ("unknown fetch site", "GET", "/api/status", {"host": HOST, "sec-fetch-site": "whatever"}, 403),
    (
        "typed address of the page",
        "GET",
        "/",
        {"host": HOST, "sec-fetch-site": "none", "sec-fetch-mode": "navigate", "sec-fetch-dest": "document"},
        200,
    ),
    ("typed address, index.html", "GET", "/index.html", {"host": HOST, "sec-fetch-site": "none"}, 200),
    ("typed address of a script", "GET", "/app.js", {"host": HOST, "sec-fetch-site": "none"}, 403),
    (
        "page in a frame of nobody",
        "GET",
        "/",
        {"host": HOST, "sec-fetch-site": "none", "sec-fetch-dest": "iframe"},
        403,
    ),
    ("link from another site to the page", "GET", "/", {"host": HOST, "sec-fetch-site": "cross-site"}, 403),
    ("script loaded by the page", "GET", "/app.js", {"host": HOST, "sec-fetch-site": "same-origin"}, 200),
    (
        "cross-site form post",
        "POST",
        "/api/estop",
        {"host": HOST, "sec-fetch-site": "cross-site", "content-type": "application/x-www-form-urlencoded"},
        403,
    ),
    (
        "json with charset",
        "POST",
        "/api/estop/reset",
        {"host": HOST, "content-type": "application/json; charset=utf-8"},
        200,
    ),
    ("JSON, upper case", "POST", "/api/estop/reset", {"host": HOST, "content-type": "Application/JSON"}, 200),
    ("no content type", "POST", "/api/estop/reset", {"host": HOST}, 415),
    (
        "form content type",
        "POST",
        "/api/estop/reset",
        {"host": HOST, "content-type": "application/x-www-form-urlencoded"},
        415,
    ),
    ("text/plain", "POST", "/api/estop/reset", {"host": HOST, "content-type": "text/plain"}, 415),
    (
        "multipart",
        "POST",
        "/api/estop/reset",
        {"host": HOST, "content-type": "multipart/form-data; boundary=x"},
        415,
    ),
    ("json lookalike", "POST", "/api/estop/reset", {"host": HOST, "content-type": "application/jsonx"}, 415),
    ("delete needs json too", "DELETE", "/api/session", {"host": HOST}, 415),
    ("delete with json", "DELETE", "/api/session", {"host": HOST, **JSON}, 200),
    ("body at the limit", "POST", "/api/estop/reset", {"host": HOST, **JSON, "content-length": "65536"}, 200),
    (
        "body over the limit",
        "POST",
        "/api/estop/reset",
        {"host": HOST, **JSON, "content-length": "65537"},
        413,
    ),
    (
        "content-length is not a number",
        "POST",
        "/api/estop/reset",
        {"host": HOST, **JSON, "content-length": "1e3"},
        400,
    ),
    (
        "negative content-length",
        "POST",
        "/api/estop/reset",
        {"host": HOST, **JSON, "content-length": "-1"},
        400,
    ),
    # A request to stop is never refused over the form of its body: neither its content type nor its
    # size is judged.  Everything else is (Host, Origin, fetch metadata, authentication).
    ("stop without content type", "POST", "/api/estop", {"host": HOST}, 200),
    ("stop as text/plain", "POST", "/api/estop", {"host": HOST, "content-type": "text/plain"}, 200),
    (
        "stop over the size limit",
        "POST",
        "/api/estop",
        {"host": HOST, **JSON, "content-length": "999999"},
        200,
    ),
    ("device stop without content type", "POST", "/api/devices/hs_1/stop", {"host": HOST}, 200),
    (
        "device stop over the size limit",
        "POST",
        "/api/devices/hs_1/stop",
        {"host": HOST, "content-type": "text/plain", "content-length": "999999"},
        200,
    ),
    ("stop from another site", "POST", "/api/estop", {"host": HOST, "origin": "https://evil.example"}, 403),
    (
        "cross-site form post of a device stop",
        "POST",
        "/api/devices/hs_1/stop",
        {"host": HOST, "sec-fetch-site": "cross-site", "content-type": "text/plain"},
        403,
    ),
    ("stop on another host", "POST", "/api/estop", {"host": "evil.example:8765"}, 421),
    ("not a stop: a chat's turn", "POST", "/api/chats/x/stop", {"host": HOST}, 415),
    ("not a stop: a deeper path", "POST", "/api/devices/hs_1/stop/x", {"host": HOST}, 415),
    ("a stop is POST only", "PUT", "/api/devices/hs_1/stop", {"host": HOST}, 405),
    ("preflight from the page", "OPTIONS", "/api/estop", {"host": HOST}, 403),
    (
        "preflight from elsewhere",
        "OPTIONS",
        "/api/estop",
        {"host": HOST, "origin": "https://evil.example", "access-control-request-method": "POST"},
        403,
    ),
    ("put", "PUT", "/api/estop", {"host": HOST, **JSON}, 405),
    ("patch", "PATCH", "/api/estop", {"host": HOST, **JSON}, 405),
    ("trace", "TRACE", "/", {"host": HOST}, 405),
    ("head", "HEAD", "/", {"host": HOST}, 200),
    ("host is checked before origin", "POST", "/api/estop", {"host": "evil.example", "origin": "null"}, 421),
    (
        "origin is checked before content type",
        "POST",
        "/api/estop/reset",
        {"host": HOST, "origin": "null"},
        403,
    ),
]


@pytest.mark.parametrize(
    ("method", "path", "headers", "expected"),
    [pytest.param(*vector[1:], id=vector[0]) for vector in REQUEST_VECTORS],
)
def test_request_vectors(method: str, path: str, headers: dict[str, str], expected: int) -> None:
    assert status_of(check_request(method, path, headers, POLICY)) == expected


def test_a_refusal_says_what_to_do_and_never_repeats_what_was_sent() -> None:
    refusal = check_request("GET", "/", {"host": "evil.example:8765"}, POLICY)
    assert isinstance(refusal, Refusal)
    body = refusal.body()
    assert body["error"]["type"] == "misdirected_request"
    assert body["error"]["message"] and body["error"]["hint"]
    assert "evil.example" not in json.dumps(body)


def test_a_console_served_over_tls_accepts_only_its_https_origin() -> None:
    secure = GatePolicy.create([HOST], secure=True)
    assert check_request("GET", "/", {"host": HOST, "origin": f"https://{HOST}"}, secure) is None
    assert status_of(check_request("GET", "/", {"host": HOST, "origin": f"http://{HOST}"}, secure)) == 403


@pytest.mark.parametrize(
    "hosts",
    [
        [],
        "127.0.0.1:8765",
        ["http://127.0.0.1:8765"],
        ["127.0.0.1:*"],
        ["*"],
        ["0.0.0.0:8765"],
        ["[::]:8765"],
        ["localhost.:8765"],
        ["127.0.0.1:8765/path"],
        [""],
        [8765],
    ],
)
def test_allowed_hosts_that_would_not_match_what_they_seem_to_are_refused(hosts: Any) -> None:
    with pytest.raises(ConfigurationError) as caught:
        GatePolicy.create(hosts)
    assert caught.value.hint


def test_which_requests_need_an_operator() -> None:
    assert authentication_required("GET", "/api/session")
    assert authentication_required("DELETE", "/api/session")
    assert authentication_required("GET", "/api/status")
    assert authentication_required("GET", "/api")
    assert authentication_required("POST", "/api/session/")
    assert not authentication_required("POST", "/api/session")
    assert not authentication_required("GET", "/")
    assert not authentication_required("GET", "/apiary.js")


# -- response headers and cookies -------------------------------------------------------------------------


def test_every_response_gets_the_security_headers() -> None:
    for path in ("/", "/app.js", "/api/status"):
        headers = dict(security_headers(path))
        assert headers["Content-Security-Policy"] == CONTENT_SECURITY_POLICY
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["Referrer-Policy"] == "no-referrer"
        assert headers["Cross-Origin-Opener-Policy"] == "same-origin"
        assert headers["Cross-Origin-Resource-Policy"] == "same-origin"
        assert headers["X-Frame-Options"] == "DENY"
        assert not any(name.lower().startswith("access-control") for name in headers)
    assert dict(security_headers("/api/status"))["Cache-Control"] == "no-store"
    assert dict(security_headers("/"))["Cache-Control"] == "no-store"
    assert dict(security_headers("/index.html"))["Cache-Control"] == "no-store"
    assert dict(security_headers("/app.js"))["Cache-Control"] == "no-cache"
    assert dict(security_headers("/app.js", refused=True))["Cache-Control"] == "no-store"


def test_the_policy_is_the_one_the_page_is_written_for() -> None:
    assert CONTENT_SECURITY_POLICY == (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )


def test_the_session_cookie_is_http_only_strict_and_secure_when_asked() -> None:
    plain = session_cookie_header("abc", secure=False)
    assert plain == "labmux_session=abc; HttpOnly; SameSite=Strict; Path=/"
    assert session_cookie_header("abc", secure=True).endswith("; Secure")


def test_a_repeated_decisive_header_makes_a_request_ambiguous() -> None:
    twice = request_headers([(b"Host", HOST.encode()), (b"host", b"evil.example")])
    assert isinstance(twice, Refusal) and twice.status == 400
    for name in (b"origin", b"authorization", b"content-type", b"sec-fetch-site", b"content-length"):
        assert isinstance(request_headers([(name, b"a"), (name.upper(), b"b")]), Refusal)
    joined = request_headers([(b"Cookie", b"a=1"), (b"cookie", b"b=2"), (b"Accept", b"x"), (b"accept", b"y")])
    assert joined == {"cookie": "a=1; b=2", "accept": "x, y"}


# -- tokens and names ---------------------------------------------------------------------------------------


def test_create_token_makes_long_random_tokens() -> None:
    first, second = create_token(), create_token()
    assert first != second
    assert len(first) >= 43
    assert validate_token(first) == first


@pytest.mark.parametrize(
    "token", ["", "short", "has a space in it, long enough", "x" * 15, None, 1234567890123456, "\u00e4" * 20]
)
def test_an_unusable_token_is_refused_without_repeating_it(token: Any) -> None:
    with pytest.raises(ConfigurationError) as caught:
        validate_token(token)
    if isinstance(token, str) and token:
        assert token not in str(caught.value)


@pytest.mark.parametrize(
    "name", ["pat", "  Pat Smith  ", "Zo\u00eb", "p", "x" * 64, "Dr. O-Neil (night shift)"]
)
def test_names_that_are_accepted(name: str) -> None:
    assert validate_operator_name(name) == name.strip()


@pytest.mark.parametrize(
    "name",
    [
        "",
        "   ",
        "x" * 65,
        "<b>pat</b>",
        "pat & sam",
        'pat "the boss"',
        "o'neil",
        "pat\nsam",
        "pat\tsam",
        "pat\x00",
        "pat\u202eevil",
        "pat\u200b",
        None,
        42,
        ["pat"],
    ],
)
def test_names_that_are_refused(name: Any) -> None:
    with pytest.raises(InvalidParametersError) as caught:
        validate_operator_name(name)
    assert caught.value.hint


# -- sessions and the sign-in limit ----------------------------------------------------------------------


def test_sessions_are_random_idle_out_and_can_be_ended() -> None:
    clock = Clock()
    store = SessionStore(clock=clock)
    first, second = store.create("pat"), store.create("sam")
    assert first.id != second.id and len(first.id) >= 43
    assert store.get(first.id) is first
    assert store.get("not-a-session-id-at-all-0000") is None
    assert store.get("") is None
    assert store.get("bearer") is None  # the record of the bearer callers is not reachable by cookie
    clock.now += 11 * 3600
    assert store.get(first.id) is first  # using a session keeps it alive
    clock.now += 2 * 3600
    assert store.get(first.id) is first
    assert store.get(second.id) is None  # 13 h without a request
    assert store.end(first.id) is first
    assert store.get(first.id) is None
    assert store.end(first.id) is None


def test_the_number_of_sessions_is_bounded() -> None:
    clock = Clock()
    store = SessionStore(clock=clock, max_sessions=3)
    sessions = []
    for name in ("a", "b", "c"):
        sessions.append(store.create(name))
        clock.now += 1
    assert store.get(sessions[0].id) is sessions[0]  # now the most recently used
    store.create("d")
    assert len(store) == 3
    assert store.get(sessions[1].id) is None  # the one unused for longest went
    assert store.get(sessions[0].id) is sessions[0]


def test_the_limiter_allows_five_failures_a_minute() -> None:
    clock = Clock()
    limiter = SignInLimiter(clock=clock)
    for _ in range(5):
        assert limiter.retry_after() == 0.0
        limiter.failed()
        clock.now += 1
    assert limiter.retry_after() == pytest.approx(55.0)
    clock.now += 54.5
    assert limiter.retry_after() == pytest.approx(0.5)
    clock.now += 0.5
    assert limiter.retry_after() == 0.0  # the oldest failure has left the window


# -- step 5: authentication ---------------------------------------------------------------------------------


def make_authenticator(clock: Clock | None = None) -> tuple[Authenticator, list[str]]:
    clock = clock or Clock()
    failures: list[str] = []
    authenticator = Authenticator(
        TOKEN,
        sessions=SessionStore(clock=clock),
        limiter=SignInLimiter(clock=clock),
        on_failure=failures.append,
    )
    return authenticator, failures


def signed_in(authenticator: Authenticator, name: str = "pat") -> Session:
    session = authenticator.sign_in(TOKEN, name)
    assert isinstance(session, Session)
    return session


def test_sign_in_with_the_token_starts_a_session_named_by_the_operator() -> None:
    authenticator, failures = make_authenticator()
    session = signed_in(authenticator, "  pat  ")
    assert session.operator == "pat"
    assert session.id != TOKEN and TOKEN not in session.id
    assert failures == []


@pytest.mark.parametrize(
    "attempt", ["", "wrong", TOKEN[:-1], TOKEN + "x", TOKEN.upper(), CLIENT_TOKEN, None, 7, ["x"], {"a": 1}]
)
def test_sign_in_with_anything_else_fails(attempt: Any) -> None:
    authenticator, failures = make_authenticator()
    outcome = authenticator.sign_in(attempt, "pat")
    assert isinstance(outcome, Refusal) and outcome.status == 401
    assert outcome.type == "unauthenticated"
    assert failures == ["signin"]
    assert len(authenticator.sessions) == 0


def test_a_bad_name_is_only_looked_at_after_the_token() -> None:
    authenticator, failures = make_authenticator()
    outcome = authenticator.sign_in("wrong", "<script>")
    assert isinstance(outcome, Refusal) and outcome.status == 401
    with pytest.raises(InvalidParametersError):
        authenticator.sign_in(TOKEN, "<script>")
    assert failures == ["signin"]  # a bad name with the right token is not a failed sign-in


def test_after_five_failures_wrong_codes_are_turned_away_unrecorded() -> None:
    clock = Clock()
    authenticator, failures = make_authenticator(clock)
    for _ in range(5):
        assert status_of(authenticator.sign_in("wrong", "pat")) == 401
    locked = authenticator.sign_in("wrong", "pat")
    assert isinstance(locked, Refusal) and locked.status == 429
    assert locked.type == "too_many_attempts" and dict(locked.headers)["Retry-After"] == "60"
    assert status_of(authenticator.sign_in(TOKEN + "x", "pat")) == 429
    assert failures == ["signin"] * 5  # a flood of guesses is not a flood of audit records
    clock.now += 30.2
    again = authenticator.sign_in("wrong", "pat")
    assert isinstance(again, Refusal) and dict(again.headers)["Retry-After"] == "30"
    clock.now += 30
    assert status_of(authenticator.sign_in("wrong", "pat")) == 401
    assert failures == ["signin"] * 6


def test_nobody_can_lock_the_operator_out_by_guessing() -> None:
    """Review finding: five wrong attempts a minute - by any local program - used to refuse the right token too."""
    authenticator, failures = make_authenticator(Clock())
    for _ in range(3):
        assert status_of(authenticator.sign_in("wrong", "pat")) == 401
    for _ in range(20):  # wrong bearer tokens count against the same limit
        refused = authenticator.authenticate("GET", {"authorization": "Bearer guess-guess-guess-guess"})
        assert isinstance(refused, Refusal) and refused.status == 401
    assert status_of(authenticator.sign_in("wrong", "pat")) == 429
    session = authenticator.sign_in(TOKEN, "pat")  # the operator, in the middle of the flood
    assert isinstance(session, Session) and session.operator == "pat"
    assert isinstance(authenticator.authenticate("POST", bearer()), Identity)
    assert status_of(authenticator.sign_in("wrong", "pat")) == 429  # and the guesser is still turned away
    assert len(failures) == 5
    with pytest.raises(InvalidParametersError):
        authenticator.sign_in(TOKEN, "<script>")


def cookie(session: Session) -> dict[str, str]:
    return {"cookie": f"labmux_session={session.id}"}


def bearer(token: str = TOKEN) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


LIVE = "labmux_session=COOKIE"


def auth_vectors() -> list[tuple[str, str, dict[str, str], int]]:
    # (what, method, headers; "COOKIE" stands for the id of a live session), expected status
    browser_get = {"sec-fetch-site": "same-origin"}
    browser_post = {"origin": ORIGIN, "sec-fetch-site": "same-origin"}
    return [
        ("nothing", "GET", {}, 401),
        ("page GET with the cookie", "GET", {"cookie": LIVE, **browser_get}, 200),
        ("page GET with the cookie and an origin", "GET", {"cookie": LIVE, "origin": ORIGIN}, 200),
        ("page POST with the cookie", "POST", {"cookie": LIVE, **browser_post}, 200),
        ("page DELETE with the cookie", "DELETE", {"cookie": LIVE, **browser_post}, 200),
        ("cookie alone, GET", "GET", {"cookie": LIVE}, 401),
        ("cookie alone, POST", "POST", {"cookie": LIVE}, 401),
        ("cookie on a POST without origin", "POST", {"cookie": LIVE, **browser_get}, 401),
        ("page GET without a cookie", "GET", browser_get, 401),
        ("unknown cookie", "GET", {"cookie": "labmux_session=" + "A" * 43, **browser_get}, 401),
        ("the token as the cookie", "GET", {"cookie": f"labmux_session={TOKEN}", **browser_get}, 401),
        ("empty cookie", "GET", {"cookie": "labmux_session=", **browser_get}, 401),
        ("cookie under another name", "GET", {"cookie": "session=COOKIE", **browser_get}, 401),
        (
            "cookie among others",
            "GET",
            {"cookie": "theme=dark; labmux_session=COOKIE; x=y", **browser_get},
            200,
        ),
        (
            "the session cookie twice",
            "GET",
            {"cookie": "labmux_session=COOKIE; labmux_session=COOKIE", **browser_get},
            200,
        ),
        # Review finding: cookies are shared between the ports of a host, so another local web
        # application can plant a second one; that used to sign the operator out for good.
        (
            "a planted cookie before the real one",
            "POST",
            {"cookie": "labmux_session=planted; labmux_session=COOKIE", **browser_post},
            200,
        ),
        (
            "a planted cookie for every path prefix of the request, then the real one",
            "POST",
            {
                "cookie": "; ".join(f"labmux_session=planted{n}" for n in range(9)) + "; " + LIVE,
                **browser_post,
            },
            200,
        ),
        (
            "a planted cookie after the real one",
            "POST",
            {"cookie": f"labmux_session=COOKIE; labmux_session={'B' * 43}", **browser_post},
            200,
        ),
        (
            "more planted cookies than any browser sends before the real one",
            "GET",
            {
                "cookie": "; ".join(f"labmux_session={n:02}{'C' * 41}" for n in range(32)) + "; " + LIVE,
                **browser_get,
            },
            401,
        ),
        (
            "two planted cookies and no real one",
            "GET",
            {"cookie": f"labmux_session={'A' * 43}; labmux_session={'B' * 43}", **browser_get},
            401,
        ),
        (
            "planted cookies do not excuse a missing origin",
            "POST",
            {"cookie": "labmux_session=planted; labmux_session=COOKIE"},
            401,
        ),
        ("bearer", "GET", bearer(), 200),
        ("bearer on a POST", "POST", bearer(), 200),
        ("bearer, scheme in lower case", "GET", {"authorization": f"bearer {TOKEN}"}, 200),
        ("bearer with a name", "GET", {**bearer(), "x-labmux-operator": "sam"}, 200),
        ("bearer with a bad name", "GET", {**bearer(), "x-labmux-operator": "<sam>"}, 400),
        ("wrong bearer", "GET", bearer("wrong-token-wrong-token-wrong-token"), 401),
        ("the MCP client's token", "GET", bearer(CLIENT_TOKEN), 401),
        ("token without a scheme", "GET", {"authorization": TOKEN}, 401),
        ("basic auth", "GET", {"authorization": f"Basic {TOKEN}"}, 401),
        ("empty bearer", "GET", {"authorization": "Bearer "}, 401),
        (
            "wrong bearer does not fall back to the cookie",
            "GET",
            {**bearer("wrong" * 8), "cookie": LIVE, **browser_get},
            401,
        ),
    ]


@pytest.mark.parametrize(
    ("method", "headers", "expected"), [pytest.param(*vector[1:], id=vector[0]) for vector in auth_vectors()]
)
def test_authentication_vectors(method: str, headers: dict[str, str], expected: int) -> None:
    authenticator, _ = make_authenticator()
    session = signed_in(authenticator)
    headers = {name: value.replace("COOKIE", session.id) for name, value in headers.items()}
    outcome = authenticator.authenticate(method, {"host": HOST, **headers})
    assert status_of(outcome) == expected
    if isinstance(outcome, Refusal):
        if expected == 401:
            assert outcome.type == "unauthenticated" and outcome.hint
        text = json.dumps(outcome.body())
        assert TOKEN not in text and CLIENT_TOKEN not in text and session.id not in text


def test_who_an_authenticated_request_is() -> None:
    authenticator, _ = make_authenticator()
    session = signed_in(authenticator, "pat")
    browser = authenticator.authenticate("GET", {**cookie(session), "sec-fetch-site": "same-origin"})
    assert isinstance(browser, Identity)
    assert (browser.operator, browser.via, browser.session) == ("pat", "cookie", session)
    program = authenticator.authenticate("GET", bearer())
    assert isinstance(program, Identity)
    assert (program.operator, program.via) == ("operator", "bearer")
    assert program.session is authenticator.sessions.bearer
    named = authenticator.authenticate("POST", {**bearer(), "x-labmux-operator": " sam "})
    assert isinstance(named, Identity) and named.operator == "sam"


def test_a_signed_out_or_idle_session_no_longer_authenticates() -> None:
    clock = Clock()
    authenticator, _ = make_authenticator(clock)
    session = signed_in(authenticator)
    headers = {**cookie(session), "sec-fetch-site": "same-origin"}
    assert isinstance(authenticator.authenticate("GET", headers), Identity)
    clock.now += 12 * 3600 + 1
    assert status_of(authenticator.authenticate("GET", headers)) == 401
    other = signed_in(authenticator)
    authenticator.sessions.end(other.id)
    assert (
        status_of(authenticator.authenticate("GET", {**cookie(other), "sec-fetch-site": "same-origin"}))
        == 401
    )


def test_wrong_bearer_tokens_are_noted_but_never_lock_out_the_right_one() -> None:
    authenticator, failures = make_authenticator()
    for _ in range(8):
        assert status_of(authenticator.authenticate("GET", bearer("wrong" * 8))) == 401
    assert failures == ["bearer"] * 5  # bounded: a flood of guesses is not a flood of records
    # A program with the token (labmux estop engage) must not be held back by somebody else's guesses.
    assert isinstance(authenticator.authenticate("POST", bearer()), Identity)


# -- the middleware, driven as plain ASGI ----------------------------------------------------------------


class Recorder:
    """A stand-in for the console's application: notes what reaches it and answers 200."""

    def __init__(self) -> None:
        self.scopes: list[dict[str, Any]] = []
        self.fail = False

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        self.scopes.append(dict(scope))
        if self.fail:
            raise RuntimeError(f"boom {TOKEN}")
        await send({"type": "http.response.start", "status": 200, "headers": [(b"cache-control", b"public")]})
        await send({"type": "http.response.body", "body": b"inner"})


async def asgi(
    app: Any,
    method: str,
    path: str,
    headers: Mapping[str, str] | list[tuple[bytes, bytes]],
    kind: str = "http",
) -> tuple[int, dict[str, str], bytes]:
    raw = headers if isinstance(headers, list) else [(k.encode(), v.encode()) for k, v in headers.items()]
    scope = {"type": kind, "method": method, "path": path, "headers": raw, "query_string": b""}
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        sent.append(dict(message))

    await app(scope, receive, send)
    if kind != "http":
        return (sent[0].get("code", 0) if sent else 0), {}, b""
    start = sent[0]
    body = b"".join(m.get("body", b"") for m in sent[1:])
    return start["status"], {k.decode(): v.decode() for k, v in start["headers"]}, body


def make_gate(mcp_app: Any = None) -> tuple[GateMiddleware, Recorder, Authenticator]:
    inner = Recorder()
    authenticator, _ = make_authenticator()
    gate = GateMiddleware(inner, policy=POLICY, authenticator=authenticator, mcp_app=mcp_app)
    return gate, inner, authenticator


async def test_the_middleware_refuses_before_the_application_sees_anything() -> None:
    gate, inner, _ = make_gate()
    status, headers, body = await asgi(gate, "GET", "/api/status", {"host": "evil.example"})
    assert status == 421
    assert inner.scopes == []
    assert json.loads(body)["error"]["type"] == "misdirected_request"
    assert headers["content-type"] == "application/json"
    assert headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert headers["cache-control"] == "no-store"
    assert headers["x-frame-options"] == "DENY"
    assert not any(name.startswith("access-control") for name in headers)

    status, headers, body = await asgi(gate, "GET", "/api/status", {"host": HOST})
    assert status == 401 and inner.scopes == []
    assert json.loads(body)["error"]["type"] == "unauthenticated"
    assert headers["www-authenticate"] == "Bearer"

    status, _, body = await asgi(gate, "HEAD", "/api/status", {"host": HOST})
    assert status == 401 and body == b""


async def test_the_middleware_passes_what_is_allowed_and_adds_the_headers() -> None:
    gate, inner, authenticator = make_gate()
    status, headers, body = await asgi(gate, "GET", "/app.js", {"host": HOST})
    assert (status, body) == (200, b"inner")
    assert headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    assert headers["cache-control"] == "no-cache"  # the gate's value, not the application's
    assert IDENTITY_KEY not in inner.scopes[-1]

    status, headers, _ = await asgi(gate, "GET", "/api/status", {"host": HOST, **bearer()})
    assert status == 200 and headers["cache-control"] == "no-store"
    identity = inner.scopes[-1][IDENTITY_KEY]
    assert isinstance(identity, Identity) and identity.via == "bearer"

    session = signed_in(authenticator)
    status, _, _ = await asgi(
        gate, "GET", "/api/status", {"host": HOST, **cookie(session), "sec-fetch-site": "same-origin"}
    )
    assert status == 200 and inner.scopes[-1][IDENTITY_KEY].operator == "pat"

    # The sign-in request itself passes without an identity; so does the page.
    status, _, _ = await asgi(gate, "POST", "/api/session", {"host": HOST, "origin": ORIGIN, **JSON})
    assert status == 200 and IDENTITY_KEY not in inner.scopes[-1]


async def test_a_request_cannot_bring_its_own_identity() -> None:
    gate, inner, _ = make_gate()
    forged = Identity("mallory", "bearer", Session("x", "mallory", 0.0, 0.0))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/app.js",
        "headers": [(b"host", HOST.encode())],
        IDENTITY_KEY: forged,
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b""}

    async def send(message: Any) -> None:
        return None

    await gate(scope, receive, send)
    assert IDENTITY_KEY not in inner.scopes[-1]


async def test_a_duplicated_host_header_is_refused() -> None:
    gate, inner, _ = make_gate()
    status, _, _ = await asgi(gate, "GET", "/", [(b"host", HOST.encode()), (b"host", b"evil.example")])
    assert status == 400 and inner.scopes == []


async def test_a_failing_application_becomes_a_plain_error_without_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate, inner, _ = make_gate()
    inner.fail = True
    with caplog.at_level(logging.ERROR):
        status, headers, body = await asgi(gate, "GET", "/app.js", {"host": HOST})
    assert status == 500
    error = json.loads(body)["error"]
    assert error["type"] == "internal_error" and error["hint"]
    assert "boom" not in body.decode() and "Traceback" not in body.decode()
    assert headers["content-security-policy"] == CONTENT_SECURITY_POLICY


async def test_websockets_are_closed_and_other_scopes_ignored() -> None:
    gate, inner, _ = make_gate()
    code, _, _ = await asgi(gate, "GET", "/api/events", {"host": HOST, **bearer()}, kind="websocket")
    assert code == 1008 and inner.scopes == []


async def test_requests_under_mcp_go_to_the_mcp_application_untouched() -> None:
    mcp = Recorder()
    gate, inner, _ = make_gate(mcp_app=mcp)
    for path in ("/mcp", "/mcp/", "/mcp/anything"):
        # No Host check, no token check, no added header: the MCP application guards itself.
        status, headers, body = await asgi(
            gate, "POST", path, {"host": "whatever.example", **bearer(CLIENT_TOKEN)}
        )
        assert (status, body) == (200, b"inner")
        assert "content-security-policy" not in headers
        assert headers["cache-control"] == "public"
        assert mcp.scopes[-1]["path"] == path
    assert inner.scopes == []
    # A path that only begins like it is the console's own business.
    status, _, _ = await asgi(gate, "GET", "/mcpx", {"host": HOST})
    assert status == 200 and len(inner.scopes) == 1 and len(mcp.scopes) == 3


async def test_without_an_mcp_application_the_path_is_just_another_path() -> None:
    gate, inner, _ = make_gate()
    status, _, _ = await asgi(gate, "POST", "/mcp", {"host": "whatever.example"})
    assert status == 421 and inner.scopes == []


# -- the same gate in front of the real application --------------------------------------------------------


@pytest.fixture
async def lab() -> AsyncIterator[Lab]:
    lab = make_lab()
    async with lab:
        yield lab


def console(lab: Lab, mcp_app: Any = None) -> Any:
    return create_app(
        lab, Toolset(lab), operator_token=TOKEN, allowed_hosts=[HOST, "localhost:8765"], mcp_app=mcp_app
    )


def client_for(app: Any) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=ORIGIN, trust_env=False)


async def test_what_an_unauthenticated_request_can_see_is_nothing(lab: Lab) -> None:
    app = console(lab)
    paths = [
        "/api",
        "/api/",
        "/api/session",
        "/api/lab",
        "/api/status",
        "/api/devices/hs_1",
        "/api/jobs",
        "/api/jobs/job-00000000",
        "/api/approvals",
        "/api/audit",
        "/api/events",
        "/api/chats",
        "/api/chats/x/events",
        "/api/no-such-thing",
    ]
    try:
        async with client_for(app) as client:
            for path in paths:
                response = await client.get(path, headers={"sec-fetch-site": "same-origin"})
                assert response.status_code == 401, path
                assert response.json()["error"]["type"] == "unauthenticated"
                assert "test lab" not in response.text and "hs_1" not in response.text
            for path in (
                "/api/estop",
                "/api/estop/reset",
                "/api/devices/hs_1/stop",
                "/api/approvals/apr-1",
                "/api/chats",
            ):
                response = await client.post(path, json={}, headers={"origin": ORIGIN})
                assert response.status_code == 401, path
            assert not lab.estop.engaged
            # The page itself is public: it holds no data of the lab.
            page = await client.get("/")
            assert page.status_code == 200
            assert "test lab" not in page.text
    finally:
        await app.state.console.aclose()


async def test_the_real_application_applies_the_gate_and_the_headers(lab: Lab) -> None:
    app = console(lab)
    try:
        async with client_for(app) as client:
            assert (await client.get("/", headers={"host": "evil.example:8765"})).status_code == 421
            assert (await client.get("/api/status", headers={"origin": "null"})).status_code == 403
            assert (await client.options("/api/estop", headers={"origin": ORIGIN})).status_code == 403
            assert (
                await client.post("/api/estop/reset", content=b"{}", headers={"content-type": "text/plain"})
            ).status_code == 415
            assert (await client.put("/api/estop", json={})).status_code == 405
            assert not lab.estop.engaged
            for response in (
                await client.get("/"),
                await client.get("/no-such-file.js"),
                await client.get("/api/status"),
                await client.get("/api/status", headers={"authorization": f"Bearer {TOKEN}"}),
                await client.post("/api/session", json={"token": "wrong", "operator": "pat"}),
            ):
                assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
                assert response.headers["x-content-type-options"] == "nosniff"
                assert response.headers["referrer-policy"] == "no-referrer"
                assert response.headers["x-frame-options"] == "DENY"
                assert response.headers["cross-origin-opener-policy"] == "same-origin"
                assert response.headers["cross-origin-resource-policy"] == "same-origin"
                assert not any(name.lower().startswith("access-control") for name in response.headers)
            assert (await client.get("/")).headers["cache-control"] == "no-store"
            assert (await client.get("/api/status")).headers["cache-control"] == "no-store"
    finally:
        await app.state.console.aclose()


async def test_the_two_tokens_are_not_interchangeable(lab: Lab) -> None:
    """The operator token opens the console, the client token the MCP endpoint, and never the other way round."""

    async def mcp_app(scope: Any, receive: Any, send: Any) -> None:
        # What labmux.mcp_server.McpHttpApp does with a request: its own token, or 401.
        supplied = dict(scope["headers"]).get(b"authorization", b"")
        status = 200 if supplied == f"Bearer {CLIENT_TOKEN}".encode() else 401
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = console(lab, mcp_app=mcp_app)
    try:
        async with client_for(app) as client:
            operator = {"authorization": f"Bearer {TOKEN}"}
            program = {"authorization": f"Bearer {CLIENT_TOKEN}"}
            assert (await client.post("/mcp", json={}, headers=program)).status_code == 200
            assert (await client.post("/mcp", json={}, headers=operator)).status_code == 401
            assert (await client.get("/api/status", headers=operator)).status_code == 200
            assert (await client.get("/api/status", headers=program)).status_code == 401
            response = await client.post("/api/session", json={"token": CLIENT_TOKEN, "operator": "pat"})
            assert response.status_code == 401
    finally:
        await app.state.console.aclose()


async def test_the_real_mcp_endpoint_keeps_its_own_token_inside_the_console(lab: Lab) -> None:
    """``labmux.mcp_server.http_app`` mounted under ``/mcp``: its lifespan runs, and the tokens stay apart."""
    pytest.importorskip("mcp")
    from labmux.mcp_server import http_app
    from labmux.web import ConsoleServer, default_allowed_hosts

    toolset = Toolset(lab)
    mcp_app = http_app(toolset, token=CLIENT_TOKEN)
    app = create_app(
        lab,
        toolset,
        operator_token=TOKEN,
        allowed_hosts=default_allowed_hosts("127.0.0.1", 0),
        mcp_app=mcp_app,
    )
    initialize = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    }
    accept = {"accept": "application/json, text/event-stream"}
    server = ConsoleServer(app, port=0)
    info = await server.start()
    try:
        async with httpx2.AsyncClient(base_url=info.url, trust_env=False, timeout=5.0) as client:
            operator = {"authorization": f"Bearer {TOKEN}", **accept}
            program = {"authorization": f"Bearer {CLIENT_TOKEN}", **accept}
            refused = await client.post("/mcp", json=initialize, headers=operator)
            assert refused.status_code == 401 and TOKEN not in refused.text
            served = await client.post("/mcp", json=initialize, headers=program)
            assert served.status_code == 200, served.text
            assert "labmux" in served.text.lower() or "result" in served.text
            assert (
                await client.get("/api/status", headers={"authorization": f"Bearer {CLIENT_TOKEN}"})
            ).status_code == 401
            assert (
                await client.get("/api/status", headers={"authorization": f"Bearer {TOKEN}"})
            ).status_code == 200
    finally:
        await server.stop()


# -- the public address (server.public_url, --public-url): a forwarding proxy such as Codespaces -----------

PUBLIC_HOST = "fluffy-space-guide-8765.app.github.dev"
PUBLIC = f"https://{PUBLIC_HOST}"
PUBLIC_POLICY = GatePolicy.create([HOST, "localhost:8765"], public_url=PUBLIC + "/")
STATE_CHANGE = {"content-type": "application/json", "sec-fetch-site": "same-origin"}
FORWARDED = {
    "x-forwarded-host": PUBLIC_HOST,
    "x-forwarded-proto": "https",
    "x-forwarded-for": "203.0.113.7",
    "forwarded": f"for=203.0.113.7;host={PUBLIC_HOST};proto=https",
}

PUBLIC_VECTORS: list[tuple[str, dict[str, str], int, int]] = [
    # (what, headers of a POST /api/estop/reset, with a public URL, without one)
    ("public host + public origin", {"host": PUBLIC_HOST, "origin": PUBLIC}, 200, 421),
    ("loopback host + public origin", {"host": HOST, "origin": PUBLIC}, 200, 403),
    ("other loopback name + public origin", {"host": "localhost:8765", "origin": PUBLIC}, 200, 403),
    ("loopback host + its own origin", {"host": HOST, "origin": ORIGIN}, 200, 200),
    ("public host + loopback origin", {"host": PUBLIC_HOST, "origin": ORIGIN}, 403, 421),
    ("public host + foreign origin", {"host": PUBLIC_HOST, "origin": "https://evil.example"}, 403, 421),
    ("loopback host + foreign origin", {"host": HOST, "origin": "https://evil.example"}, 403, 403),
    ("public origin over http", {"host": PUBLIC_HOST, "origin": f"http://{PUBLIC_HOST}"}, 403, 421),
    ("public name on another port", {"host": f"{PUBLIC_HOST}:8443", "origin": PUBLIC}, 421, 421),
    ("a neighbouring codespace", {"host": "other-8765.app.github.dev", "origin": PUBLIC}, 421, 421),
    ("foreign host + public origin", {"host": "evil.example", "origin": PUBLIC}, 421, 421),
    ("null origin", {"host": PUBLIC_HOST, "origin": "null"}, 403, 421),
    (
        "public host, cross-site fetch",
        {"host": PUBLIC_HOST, "origin": PUBLIC, "sec-fetch-site": "cross-site"},
        403,
        421,
    ),
    # Forged proxy headers change nothing: the decision is the same as without them.
    ("forged: foreign host", {"host": "evil.example", "origin": PUBLIC, **FORWARDED}, 421, 421),
    ("forged: loopback + public origin", {"host": HOST, "origin": PUBLIC, **FORWARDED}, 200, 403),
    ("forged: foreign origin", {"host": HOST, "origin": "https://evil.example", **FORWARDED}, 403, 403),
]


@pytest.mark.parametrize(
    ("headers", "with_public", "without_public"),
    [pytest.param(*vector[1:], id=vector[0]) for vector in PUBLIC_VECTORS],
)
def test_public_url_vectors(headers: dict[str, str], with_public: int, without_public: int) -> None:
    sent = {**STATE_CHANGE, **headers}
    assert status_of(check_request("POST", "/api/estop/reset", sent, PUBLIC_POLICY)) == with_public
    assert status_of(check_request("POST", "/api/estop/reset", sent, POLICY)) == without_public


def test_the_public_url_extends_exactly_the_two_allow_lists() -> None:
    assert PUBLIC_POLICY.allowed_hosts == frozenset({HOST, "localhost:8765", PUBLIC_HOST})
    assert PUBLIC_POLICY.public_origin == PUBLIC
    assert PUBLIC_POLICY.scheme == "http"  # the console itself still speaks plain http
    assert PUBLIC_POLICY.cookies_secure
    plain = GatePolicy.create([HOST], public_url="http://lab-pc.example:8080")
    assert plain.public_origin == "http://lab-pc.example:8080"
    assert "lab-pc.example:8080" in plain.allowed_hosts
    assert not plain.cookies_secure
    assert not POLICY.cookies_secure and POLICY.public_origin is None


@pytest.mark.parametrize(
    ("url", "origin", "host"),
    [
        (PUBLIC, PUBLIC, PUBLIC_HOST),
        (PUBLIC + "/", PUBLIC, PUBLIC_HOST),
        ("HTTPS://Fluffy-Space-Guide-8765.App.GitHub.dev", PUBLIC, PUBLIC_HOST),
        ("https://lab.example:443", "https://lab.example", "lab.example"),
        ("https://lab.example:8443", "https://lab.example:8443", "lab.example:8443"),
        ("http://lab.example:80/", "http://lab.example", "lab.example"),
        ("  http://10.0.0.5:8765  ", "http://10.0.0.5:8765", "10.0.0.5:8765"),
    ],
)
def test_public_urls_that_are_accepted(url: str, origin: str, host: str) -> None:
    from labmux.web.security import parse_public_url

    assert parse_public_url(url) == (origin, host)


@pytest.mark.parametrize(
    "url",
    [
        "",
        None,
        8765,
        "fluffy-8765.app.github.dev",
        "ftp://lab.example",
        "https://",
        "https://lab.example/console",
        "https://lab.example/?a=1",
        "https://lab.example/#x",
        "https://user:secret@lab.example",
        "https://0.0.0.0:8765",
        "https://lab.example.:8765",
        "https://*.app.github.dev",
        "https://lab.example:99999",
    ],
)
def test_public_urls_that_are_refused(url: Any) -> None:
    from labmux.web.security import parse_public_url

    with pytest.raises(ConfigurationError) as caught:
        parse_public_url(url)
    assert caught.value.hint
    assert "secret" not in str(caught.value)
    if url is not None:  # None to GatePolicy.create means "no public address"
        with pytest.raises(ConfigurationError):
            GatePolicy.create([HOST], public_url=url)


async def test_the_session_cookie_is_secure_only_behind_an_https_public_url(lab: Lab) -> None:
    for public_url, secure in ((PUBLIC, True), ("http://lab-pc.example:8765", False), (None, False)):
        app = create_app(lab, Toolset(lab), operator_token=TOKEN, allowed_hosts=[HOST], public_url=public_url)
        try:
            transport = httpx2.ASGITransport(app=app)
            async with httpx2.AsyncClient(transport=transport, base_url=ORIGIN, trust_env=False) as client:
                response = await client.post(
                    "/api/session",
                    json={"token": TOKEN, "operator": "pat"},
                    headers={"origin": PUBLIC if public_url == PUBLIC else ORIGIN},
                )
                assert response.status_code == 200, response.text
                assert response.headers["set-cookie"].endswith("; Secure") is secure
                ended = await client.delete(
                    "/api/session",
                    headers={
                        **JSON,
                        "sec-fetch-site": "same-origin",
                        "origin": PUBLIC if public_url == PUBLIC else ORIGIN,
                        "cookie": response.headers["set-cookie"].split(";", 1)[0],
                    },
                )
                assert ended.status_code in (200, 204)
                assert ("; Secure" in ended.headers.get("set-cookie", "")) is secure
        finally:
            await app.state.console.aclose()
