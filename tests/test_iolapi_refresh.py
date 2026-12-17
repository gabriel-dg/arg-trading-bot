"""The new API's token is renewed while it is still valid, every refresh or login
failure keeps its HTTP status and a fixed reason, and a refused refresh falls back to
one visible password login.

HTTP goes through httpx.MockTransport; every value is invented. SECRETS must never
reach an error, a recorded failure or a log line.
"""
import json
import logging
from datetime import datetime, timezone

import httpx
import pytest

from argbot.brokers.iol.exceptions import IOLAuthNetworkError, IOLAuthRejectedError, IOLAuthServerError
from argbot.brokers.iol.iolapi import DOCUMENTED_ACCESS_SECONDS, IOLApiAuth, IOLApiClient

BASE = "https://iolapi.invalid"
USER, PASSWORD = "user-sentinel-abc", "password-sentinel-abc"
SECRETS = (USER, PASSWORD, "access-sentinel", "refresh-sentinel")
AUTH_EVENTS = "argbot.brokers.iol.auth_events"


def envelope(data):
    return {"meta": {"status_code": 200}, "data": data, "error": None}


class Clock:
    def __init__(self, start=1_000_000.0):
        self.now = start

    def __call__(self):
        return self.now


class TokenServer:
    """/auth/token and any read. Each grant issues its own token, valid `life` seconds
    (expires_in left out with send_expires_in=False). A refresh asked once the access
    token has expired is recorded and, with `strict`, refused; a read with an unknown
    or expired token gets 401 and is recorded. `refresh_answer` may answer (or raise
    for) a refresh before the normal handling."""

    def __init__(self, clock, *, life=1200, send_expires_in=True, expires_at=None, strict=True,
                 refresh_answer=None):
        self.clock, self.life, self.send_expires_in, self.expires_at = clock, life, send_expires_in, expires_at
        self.strict, self.refresh_answer = strict, refresh_answer
        self.grants, self.tokens, self.issued = [], {}, 0
        self.current = self.refresh_token = None
        self.late_refreshes, self.expired_reads = [], []

    def issue(self):
        self.issued += 1
        token = f"access-sentinel-{self.issued}"
        self.tokens[token] = self.clock() + self.life
        self.current, self.refresh_token = token, f"refresh-sentinel-{self.issued}"
        data = {"access_token": token, "refresh_token": self.refresh_token, "token_type": "bearer"}
        if self.send_expires_in:
            data["expires_in"] = self.life
        if self.expires_at is not None:
            data["expires_at"] = self.expires_at
        return httpx.Response(200, json=envelope(data))

    def __call__(self, request):
        if request.url.path == "/auth/token":
            body = json.loads(request.content)
            self.grants.append(body["grant_type"])
            if body["grant_type"] == "refresh_token":
                answer = self.refresh_answer(request) if self.refresh_answer else None
                if answer is not None:
                    return answer
                if body.get("refresh_token") != self.refresh_token:
                    return httpx.Response(401, json={})
                if self.clock() >= self.tokens[self.current]:
                    self.late_refreshes.append(self.clock())
                    if self.strict:
                        return httpx.Response(401, json={})
            return self.issue()
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if token not in self.tokens or self.clock() >= self.tokens[token]:
            self.expired_reads.append(self.clock())
            return httpx.Response(401, json={})
        return httpx.Response(200, json=envelope({"ok": True}))


def auth_for(http, clock, **kw):
    return IOLApiAuth(USER, PASSWORD, http_client=http, base_url=BASE, clock=clock, **kw)


def no_secrets(*texts):
    return not [s for s in SECRETS for t in texts if s in t]


# -- token life and renewal time ------------------------------------------------------

@pytest.mark.parametrize("send,expected", [(True, 1200), (False, DOCUMENTED_ACCESS_SECONDS)])
def test_the_life_comes_from_expires_in_and_defaults_to_the_documented_900_s(send, expected):
    clock = Clock()
    server = TokenServer(clock, life=1200, send_expires_in=send)
    with httpx.Client(transport=httpx.MockTransport(server)) as http:
        auth = auth_for(http, clock, refresh_margin=300)
        auth.headers()
        assert auth.refresh_due_at() == clock() + expected - 300
        clock.now += expected - 300 - 1
        auth.headers()  # still fresh: no request
        assert server.grants == ["password"]
        clock.now += 1  # due: renewed while the token is still valid
        assert auth.headers()["Authorization"] == "Bearer access-sentinel-2"
    assert server.grants == ["password", "refresh_token"] and server.late_refreshes == []


@pytest.mark.parametrize("offset,due", [(600, 540), (-600, 1140), (3600, 1140)])
def test_an_earlier_expires_at_wins_and_one_already_past_is_ignored(offset, due):
    clock = Clock()
    stamp = datetime.fromtimestamp(clock() + offset, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    with httpx.Client(transport=httpx.MockTransport(TokenServer(clock, expires_at=stamp))) as http:
        auth = auth_for(http, clock)  # the default 60 s margin
        auth.headers()
        assert auth.refresh_due_at() == clock() + due


def test_an_unreadable_expires_at_is_ignored():
    clock = Clock()
    with httpx.Client(transport=httpx.MockTransport(TokenServer(clock, expires_at="not a time"))) as http:
        auth = auth_for(http, clock)
        auth.headers()
        assert auth.refresh_due_at() == clock() + 1140


def test_the_margin_never_exceeds_half_the_life_so_a_new_token_is_not_renewed_at_once():
    clock = Clock()
    server = TokenServer(clock, life=300)
    with httpx.Client(transport=httpx.MockTransport(server)) as http:
        auth = auth_for(http, clock, refresh_margin=3600)
        auth.headers()
        auth.headers()
        assert server.grants == ["password"] and auth.refresh_due_at() == clock() + 150


def test_refresh_if_due_renews_only_once_due():
    clock = Clock()
    server = TokenServer(clock)
    with httpx.Client(transport=httpx.MockTransport(server)) as http:
        auth = auth_for(http, clock, refresh_margin=180)
        assert auth.refresh_due_at() is None and auth.refresh_if_due() is False
        auth.headers()
        clock.now += 1200 - 181
        assert auth.refresh_if_due() is False
        clock.now += 1
        assert auth.refresh_if_due() is True
    assert server.grants == ["password", "refresh_token"] and server.late_refreshes == []


@pytest.mark.parametrize("margin", [-1, True, "60"])
def test_an_invalid_margin_is_refused(margin):
    with pytest.raises(ValueError):
        IOLApiAuth(USER, PASSWORD, http_client=None, refresh_margin=margin)


# -- a bot's polling cadence ------------------------------------------------------------

@pytest.mark.parametrize("life", [1200, DOCUMENTED_ACCESS_SECONDS])
def test_a_read_every_poll_renews_while_valid_and_spends_one_login(life):
    """Two and a half hours of a 300 s poll against a server that refuses late renewals:
    with a margin of one poll plus slack, one password login and no expired token sent."""
    poll_seconds = 300
    clock = Clock()
    server = TokenServer(clock, life=life, strict=True)
    with httpx.Client(transport=httpx.MockTransport(server)) as http:
        client = IOLApiClient(auth_for(http, clock, refresh_margin=poll_seconds + 180), http)
        for _ in range(31):
            assert client.balances() == {"ok": True}
            clock.now += poll_seconds
    assert server.grants.count("password") == 1 and server.grants.count("refresh_token") >= 8
    assert server.late_refreshes == [] and server.expired_reads == []
    assert client.auth.fallback_logins == 0 and client.auth.failures == []


# -- failures keep their HTTP status ----------------------------------------------------

@pytest.mark.parametrize("answer,status,reason,fields", [
    (lambda r: httpx.Response(400, json={"data": None, "error": {"message": "refresh-sentinel-1 user-sentinel-abc"}}),
     400, "refused", []),
    (lambda r: httpx.Response(200, json=envelope({"access_token": "access-sentinel-x", "token_type": "bearer"})),
     200, "unrecognized_response", ["refresh_token"]),
    (lambda r: httpx.Response(302, headers={"Location": "https://elsewhere.invalid/"}),
     302, "unexpected_status", []),
])
def test_a_refused_refresh_keeps_its_status_and_falls_back_to_one_visible_login(caplog, answer, status, reason,
                                                                                 fields):
    caplog.set_level(logging.WARNING, logger=AUTH_EVENTS)
    clock = Clock()
    server = TokenServer(clock, refresh_answer=answer)
    with httpx.Client(transport=httpx.MockTransport(server)) as http:
        auth = auth_for(http, clock)
        auth.headers()
        clock.now += 1150  # due, still valid
        assert auth.headers()["Authorization"] == "Bearer access-sentinel-2"
    assert server.grants == ["password", "refresh_token", "password"]
    assert auth.fallback_logins == 1
    assert auth.failures == [{"grant": "refresh_token", "http_status": status, "reason": reason, "fields": fields}]
    events = [r.getMessage() for r in caplog.records if r.name == AUTH_EVENTS]
    assert len(events) == 1 and f"HTTP {status}" in events[0] and reason in events[0]
    assert no_secrets(*events, json.dumps(auth.failures))


@pytest.mark.parametrize("kind,status,reason", [(IOLAuthNetworkError, None, "no_answer"),
                                                (IOLAuthServerError, 503, "server_error")])
def test_a_refresh_without_answer_or_answered_5xx_keeps_the_refresh_token_and_spends_no_login(kind, status,
                                                                                               reason):
    clock = Clock()
    pending = [True]

    def answer(request):
        if not pending:
            return None
        pending.pop()
        if kind is IOLAuthNetworkError:
            raise httpx.ConnectError("no route", request=request)
        return httpx.Response(503, json={})
    server = TokenServer(clock, refresh_answer=answer)
    with httpx.Client(transport=httpx.MockTransport(server)) as http:
        auth = auth_for(http, clock)
        auth.headers()
        clock.now += 1150  # due, still valid
        with pytest.raises(kind) as info:
            auth.headers()
        assert (info.value.status_code, info.value.reason, info.value.grant) == (status, reason, "refresh_token")
        assert no_secrets(str(info.value))
        # The kept refresh token works at the next request: no password login spent.
        assert auth.headers()["Authorization"] == "Bearer access-sentinel-2"
    assert server.grants == ["password", "refresh_token", "refresh_token"]
    assert auth.fallback_logins == 0 and len(auth.failures) == 1


def test_a_refused_password_login_keeps_its_status_and_no_secret():
    clock = Clock()

    def handler(request):
        return httpx.Response(401, json={"data": None, "error": {"message": f"{USER} {PASSWORD}"}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        auth = auth_for(http, clock)
        with pytest.raises(IOLAuthRejectedError) as info:
            auth.headers()
    assert (info.value.status_code, info.value.reason, info.value.grant) == (401, "refused", "password")
    assert auth.failures == [{"grant": "password", "http_status": 401, "reason": "refused", "fields": []}]
    assert no_secrets(str(info.value), json.dumps(auth.failures))


def test_a_401_that_persists_on_a_read_keeps_its_status():
    clock = Clock()
    server = TokenServer(clock)

    def handler(request):
        return server(request) if request.url.path == "/auth/token" else httpx.Response(401, json={})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = IOLApiClient(auth_for(http, clock), http)
        with pytest.raises(IOLAuthRejectedError) as info:
            client.balances()
    assert (info.value.status_code, info.value.reason) == (401, "token_refused")
    assert server.grants == ["password", "refresh_token"]
    assert no_secrets(str(info.value))
