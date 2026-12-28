"""The session budget and the live guard on the paths of both APIs.

The new API (broker_api "iolapi", the default) logs in at /auth/token with JSON and
reads prices at /broker/market-data and /broker/assets; v2 keeps /token, Cotizacion
and seriehistorica, tested here for regressions. Placeholder symbols, synthetic
dates, MockTransport only: no credentials, no network.
"""
import logging
import re
from datetime import date, datetime, timedelta

import httpx
import pytest

from test_iolapi_readers import FakeAuth, answering, recent_book
from test_iolapi_readers import TODAY as PROOF_TODAY
from test_iolapi_refresh import AUTH_EVENTS, Clock, TokenServer, auth_for, no_secrets
from argbot.brokers.iol.budget import (DEFAULT_BROKER_API, IOLAPI_REQUEST_FACTOR, LOGIN_PATHS,
                                       PASSWORD_GRANT_LIMIT, BudgetTransport, SessionBudget, grant_type,
                                       market_read, quote_read, session_limits)
from argbot.brokers.iol.iolapi import IOLApiAuth, IOLApiClient
from argbot.brokers.iol.iolapi_readers import PROOF_ORDERS, AccountNotProven, prove_account
from argbot.execution import QUOTE_EXPIRED, ExecutionBlocked, ExecutionController, RequestNotSent
from argbot.live import guard_request
from argbot.strategy.candidate import ART

URL = "https://offline.invalid"
DAY = date(2030, 3, 14)
EARLY = datetime(2030, 3, 14, 9, 0, tzinfo=ART)     # before the session opens
INSIDE = datetime(2030, 3, 14, 11, 0, tzinfo=ART)   # inside the session


class Book:
    """The controller's state, without a file."""

    def __init__(self):
        self.state = {}

    def _commit(self, state):
        self.state = state


def login(grant="password"):
    return httpx.Request("POST", URL + "/auth/token", json={"grant_type": grant})


def v2_login(grant="password"):
    return httpx.Request("POST", URL + "/token", data={"grant_type": grant, "username": "u", "password": "p"})


def get(path):
    return httpx.Request("GET", URL + path)


def mutations():
    return [httpx.Request("POST", URL + "/broker/orders"), httpx.Request("DELETE", URL + "/broker/orders/770001"),
            httpx.Request("POST", URL + "/api/v2/operar/Comprar"),
            httpx.Request("DELETE", URL + "/api/v2/operaciones/770001")]


# -- limits and paths -------------------------------------------------------------------

def test_login_paths_are_the_two_token_endpoints():
    assert LOGIN_PATHS == frozenset({"/token", "/auth/token"})


def test_session_limits_double_the_configured_budget_only_for_the_new_api():
    base = {"http_session_budget": 1500, "http_management_reserve": 150}
    assert IOLAPI_REQUEST_FACTOR == 2
    assert DEFAULT_BROKER_API == "iolapi" and session_limits(base) == (3000, 300)  # absent means iolapi
    assert session_limits(dict(base, broker_api="v2")) == (1500, 150)
    assert session_limits(dict(base, broker_api="iolapi")) == (3000, 300)


@pytest.mark.parametrize("path,expected", [
    ("/api/v2/bCBA/Titulos/QA0/Cotizacion", (True, "QA0", False)),
    ("/api/v2/bCBA/Titulos/QA0/Cotizacion/seriehistorica/2030-01-01/2030-03-01/sinAjustar", (True, "QA0", True)),
    ("/broker/market-data/QA0/quote", (True, "QA0", False)),
    ("/broker/market-data/QA0/depth", (True, "QA0", False)),
    ("/broker/market-data/QA0/bars", (True, "QA0", True)),
    ("/broker/assets/QA0", (True, "QA0", False)),
    ("/broker/accounts/AR/balances", (False, None, False)),
    ("/broker/accounts/activities/operations", (False, None, False)),
    ("/broker/orders", (False, None, False)),
    ("/api/v2/estadocuenta", (False, None, False)),
    ("/auth/token", (False, None, False)),
    ("/token", (False, None, False)),
])
def test_market_reads_of_both_apis(path, expected):
    assert market_read(path) == expected


@pytest.mark.parametrize("request_,expected", [
    (login(), "password"), (login("refresh_token"), "refresh_token"),
    (v2_login(), "password"), (v2_login("refresh_token"), "refresh_token"),
    (httpx.Request("POST", URL + "/auth/token", content=b"not json"), "password"),
    (httpx.Request("POST", URL + "/auth/token", content=b"[1]"), "password"),
    (httpx.Request("POST", URL + "/auth/token", json={"grant_type": 5}), "password"),
    (httpx.Request("POST", URL + "/auth/token", json={}), "password"),
    (httpx.Request("POST", URL + "/auth/token", content=b"\xff\xfe"), "password"),
    (httpx.Request("POST", URL + "/token", content=b""), "password"),
    (httpx.Request("POST", URL + "/token", content=b"\xff\xfe"), "password"),
])
def test_an_unreadable_login_counts_as_a_password_login(request_, expected):
    assert grant_type(request_) == expected


# -- budget -----------------------------------------------------------------------------

def test_password_logins_of_both_apis_count_against_one_session_limit():
    budget = SessionBudget(Book(), DAY, 100, 10)
    for i in range(PASSWORD_GRANT_LIMIT):
        budget.charge(login() if i % 2 else v2_login())
    budget.charge(login("refresh_token"))
    budget.charge(v2_login("refresh_token"))
    counter = budget.controller.state["http_budget"]
    assert counter["password_grants"] == PASSWORD_GRANT_LIMIT and counter["used"] == PASSWORD_GRANT_LIMIT + 2
    for request in (login(), v2_login(), httpx.Request("POST", URL + "/auth/token", content=b"not json")):
        with pytest.raises(ExecutionBlocked, match="login limit"):
            budget.charge(request)
    assert counter["used"] == PASSWORD_GRANT_LIMIT + 2  # a refused login is never charged


def test_new_api_prices_spend_the_market_share_and_held_symbols_the_reserve():
    budget = SessionBudget(Book(), DAY, 10, 7)
    budget.priority = {"AAA"}
    for path in ("/broker/market-data/BBB/quote", "/broker/market-data/BBB/depth", "/broker/assets/BBB"):
        budget.charge(get(path))
    with pytest.raises(ExecutionBlocked, match="reserve"):
        budget.charge(get("/broker/market-data/BBB/quote"))  # the market share is spent
    with pytest.raises(ExecutionBlocked, match="reserve"):
        budget.charge(get("/broker/market-data/AAA/bars"))  # a history never uses the reserve
    budget.charge(get("/broker/market-data/AAA/quote"))
    budget.charge(get("/broker/market-data/AAA/depth"))
    budget.charge(get("/broker/accounts/AR/balances"))
    counter = budget.controller.state["http_budget"]
    assert (counter["used"], counter["market_data"]) == (6, 5)


def test_v2_prices_keep_their_share_and_reserve():
    budget = SessionBudget(Book(), DAY, 4, 2)
    budget.priority = {"AAA"}
    for _ in range(2):
        budget.charge(get("/api/v2/bCBA/Titulos/BBB/Cotizacion"))
    with pytest.raises(ExecutionBlocked, match="reserve"):
        budget.charge(get("/api/v2/bCBA/Titulos/AAA/Cotizacion/seriehistorica/2030-01-01/2030-03-01/sinAjustar"))
    budget.charge(get("/api/v2/bCBA/Titulos/AAA/Cotizacion"))
    budget.charge(get("/api/v2/estadocuenta"))
    with pytest.raises(ExecutionBlocked, match="budget exhausted"):
        budget.charge(get("/api/v2/estadocuenta"))
    counter = budget.controller.state["http_budget"]
    assert (counter["used"], counter["market_data"]) == (4, 3)


def test_only_quote_and_book_reads_get_the_five_second_bound():
    seen = {}

    def respond(request):
        seen[request.url.path] = request.extensions["timeout"]["read"]
        return httpx.Response(200, json={})
    transport = BudgetTransport(httpx.MockTransport(respond), SessionBudget(Book(), DAY, 100, 10),
                                quote_timeout_seconds=5)
    fast = ("/broker/market-data/AAA/quote", "/broker/market-data/AAA/depth", "/api/v2/bCBA/Titulos/AAA/Cotizacion")
    slow = ("/broker/market-data/AAA/bars", "/broker/assets/AAA", "/broker/accounts/AR/balances",
            "/api/v2/bCBA/Titulos/AAA/Cotizacion/seriehistorica/2030-01-01/2030-03-01/sinAjustar")
    with httpx.Client(transport=transport, timeout=25) as http:
        for path in fast + slow:
            http.get(URL + path)
    assert seen == {**{path: 5.0 for path in fast}, **{path: 25.0 for path in slow}}
    assert [quote_read(get(path)) for path in fast + slow] == [True] * 3 + [False] * 4
    assert not quote_read(httpx.Request("POST", URL + "/broker/market-data/AAA/quote"))


def test_a_refused_login_stays_a_refusal_and_a_refused_mutation_is_not_sent():
    def refuse(request):
        raise ExecutionBlocked("HTTP budget exhausted")
    transport = BudgetTransport(httpx.MockTransport(lambda r: pytest.fail("sent")), Book(), before_send=refuse)
    for request in (login(), v2_login()):
        with pytest.raises(ExecutionBlocked) as caught:
            transport.handle_request(request)
        assert type(caught.value) is ExecutionBlocked  # a login is no unsent order
    for request in mutations():
        with pytest.raises(RequestNotSent) as caught:
            transport.handle_request(request)
        assert caught.value.code == "HTTP budget exhausted"


# -- live guard -------------------------------------------------------------------------

def no_orders():
    return type("Controller", (), {"state": {"orders": {}}})()


def test_logins_and_reads_of_both_apis_pass_the_live_guard_outside_the_session():
    for request in (login(), login("refresh_token"), v2_login(), v2_login("refresh_token"),
                    get("/broker/accounts/AR/balances"), get("/api/v2/estadocuenta")):
        assert guard_request(request, no_orders(), DAY, now=EARLY) is None


def test_mutations_of_both_apis_are_refused_outside_the_session():
    late = datetime(2030, 3, 14, 17, 0, tzinfo=ART)
    other_day = INSIDE + timedelta(days=1)
    lookalike = httpx.Request("POST", URL + "/auth/token/extra")
    for when in (EARLY, late, other_day):
        for request in mutations() + [lookalike]:
            with pytest.raises(ExecutionBlocked, match="outside admitted session"):
                guard_request(request, no_orders(), DAY, now=when)


def test_a_new_api_order_inside_the_session_still_needs_its_quote_unexpired():
    post = httpx.Request("POST", URL + "/broker/orders")
    with pytest.raises(ExecutionBlocked, match=re.escape(QUOTE_EXPIRED)):
        guard_request(post, no_orders(), DAY, now=INSIDE)
    for expires, passes in ((INSIDE + timedelta(seconds=30), True), (INSIDE - timedelta(seconds=1), False)):
        controller = type("Controller", (), {"state": {"orders": {"L1": {
            "state": "submitting", "quote_expires_at": expires.isoformat()}}}})()
        if passes:
            assert guard_request(post, controller, DAY, now=INSIDE) is None
        else:
            with pytest.raises(ExecutionBlocked, match=re.escape(QUOTE_EXPIRED)):
                guard_request(post, controller, DAY, now=INSIDE)
    assert guard_request(httpx.Request("DELETE", URL + "/broker/orders/770001"), no_orders(), DAY, now=INSIDE) is None


# -- the new API through the real budget ---------------------------------------------------

def test_refused_refreshes_spend_at_most_the_session_login_cap(tmp_path, caplog):
    """Every refresh refused: each refusal is followed by one visible password login,
    charged to the session budget, until its cap refuses the next one before sending."""
    caplog.set_level(logging.WARNING, logger=AUTH_EVENTS)
    clock = Clock()
    server = TokenServer(clock, refresh_answer=lambda r: httpx.Response(401, json={}))
    folder, account = tmp_path / "state", f"fixture-{tmp_path}-cap"
    ExecutionController.prepare(folder, account, cash="1000", fee_reserve=".01")
    with ExecutionController(folder, account, None) as c:
        budget = SessionBudget(c, DAY, 100, 10)
        with httpx.Client(transport=BudgetTransport(httpx.MockTransport(server), budget)) as http:
            auth = auth_for(http, clock)
            auth.headers()
            with pytest.raises(ExecutionBlocked, match="login limit"):
                for _ in range(PASSWORD_GRANT_LIMIT + 2):
                    clock.now += 1200
                    auth.headers()
        counter = dict(c.state["http_budget"])
    assert server.grants.count("password") == counter["password_grants"] == PASSWORD_GRANT_LIMIT
    assert server.grants.count("refresh_token") == auth.fallback_logins == PASSWORD_GRANT_LIMIT
    events = [r.getMessage() for r in caplog.records if r.name == AUTH_EVENTS]
    assert len(events) == PASSWORD_GRANT_LIMIT and all("HTTP 401" in e for e in events)
    assert no_secrets(*events)


@pytest.mark.parametrize("total,refused", [(4, False), (2, True)])
def test_the_account_proof_spends_the_session_budget_and_stops_at_it(tmp_path, total, refused):
    orders = recent_book()
    folder, account = tmp_path / "state", f"fixture-{tmp_path}-proof"
    ExecutionController.prepare(folder, account, cash="1000", fee_reserve=".01")
    with ExecutionController(folder, account, None) as c:
        transport = BudgetTransport(httpx.MockTransport(answering(orders)), SessionBudget(c, PROOF_TODAY, total, 1))
        with httpx.Client(transport=transport) as http:
            client = IOLApiClient(FakeAuth(), http)
            if refused:
                with pytest.raises(AccountNotProven, match="read_failed"):
                    prove_account(client, orders, PROOF_TODAY)
            else:
                assert prove_account(client, orders, PROOF_TODAY) == PROOF_ORDERS
        used = c.state["http_budget"]["used"]
    assert used == min(total, PROOF_ORDERS)


def test_a_new_api_login_and_quote_pass_the_real_chain(tmp_path, monkeypatch):
    import socket
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("real socket"))
    account = f"fixture-{tmp_path}-chain"
    cfg = {"broker_api": "iolapi", "http_session_budget": 50, "http_management_reserve": 5}
    ExecutionController.prepare(tmp_path / "state", account, cash="1000", fee_reserve=".01")
    seen = []

    def respond(request):
        seen.append((request.method, request.url.path, request.extensions["timeout"]["read"]))
        if request.url.path == "/auth/token":
            data = {"access_token": "a", "refresh_token": "r", "expires_in": 900, "token_type": "bearer"}
        else:
            data = {"symbol": "AAA"}
        return httpx.Response(200, json={"meta": {}, "data": data, "error": None})
    with ExecutionController(tmp_path / "state", account, None) as c:
        budget = SessionBudget(c, DAY, *session_limits(cfg))
        transport = BudgetTransport(httpx.MockTransport(respond), budget, quote_timeout_seconds=5,
                                    before_send=lambda r: guard_request(r, c, DAY, now=EARLY))
        with httpx.Client(transport=transport, timeout=25) as http:
            client = IOLApiClient(IOLApiAuth("fictional", "fictional", http_client=http, base_url=URL), http)
            assert client.quote("AAA") == {"symbol": "AAA"}
        counter = dict(c.state["http_budget"])
    assert seen == [("POST", "/auth/token", 25.0), ("GET", "/broker/market-data/AAA/quote", 5.0)]
    assert (counter["total"], counter["reserve"], counter["used"], counter["market_data"],
            counter["password_grants"]) == (100, 10, 2, 1, 1)
