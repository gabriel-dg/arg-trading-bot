"""Live wiring of the broker_api switch: run_live_iol uses one whole API, iolapi by default.

The new API (iolapi) never falls back to v2: whatever it needs that is
missing stops the session. It proves the configured account before the first
reconciliation and any order, and runs with the HTTP libraries silenced (httpx logs
whole URLs, transaction_id included). Only a state without recent finished orders asks
v2, once per session and read-only, which account the credentials belong to.

Offline: httpx.MockTransport, a stub candidate, a synthetic clock. Every symbol, account,
order number and amount here is invented.
"""
import io
import json
import logging
import socket
import sys
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from test_iolapi_market import RECEIVED, FakeMarketClient
from test_iolapi_readers import (NUMBERS, OPS, DatedIOL, balances, book, book_order, client_for, dated_order,
                                 envelope, listing, positions, row_for)
from test_operational_candidate import config as candidate_config
from argbot import live, logging_config, ntp
from argbot.brokers.iol.adapter import IOLExecutionBroker, NoReplayIOLClient
from argbot.brokers.iol.budget import DEFAULT_BROKER_API
from argbot.brokers.iol.exceptions import IOLAuthError
from argbot.brokers.iol.iolapi import IOLApiClient, IOLApiExecutionBroker
from argbot.brokers.iol.iolapi_market import IOLApiMarket
from argbot.brokers.iol.iolapi_readers import PROOF_REASONS, AccountNotProven, art_today
from argbot.brokers.iol.market import IOLMarket
from argbot.execution import ExecutionBlocked, ExecutionController
from argbot.market import quote as validate_quote
from argbot.strategy import candidate
from argbot.strategy.candidate import validate_config

DAY = date(2027, 3, 10)  # a Wednesday of the reviewed calendar: the session the stub candidate is admitted to
ENV = {"LIVE_TRADING": "true", "IOL_USERNAME": "fictional-user", "IOL_PASSWORD": "fictional-pass"}
BALANCES = "/broker/accounts/AR/balances"
POSITIONS = "/broker/accounts/AR/positions"
SECRETS = (NUMBERS[0], "900001")
V2_HOST = "api.invertironline.com"
V2_SECRETS = ("v2-access-secret", "v2-refresh-secret", "fictional-user", "fictional-pass")
ACCOUNT_PREFIX = "IOL:inversion_Argentina_Pesos:"
# Not the root logger: pytest swaps its own handlers there between test phases.
LOGGERS = live.API_LOGGERS + ("httpcore.http11", "argbot.brokers.iol.auth_events", "argbot.live", "argbot")


@pytest.fixture(autouse=True)
def restore_loggers():
    """run_live_iol silences process-wide loggers; later tests must find them as they were
    (test_logging_redaction reads argbot.brokers.iol.client and .auth at INFO/DEBUG)."""
    saved = []
    for name in LOGGERS:
        logger = logging.getLogger(name)
        saved.append((logger, logger.level, logger.disabled, list(logger.handlers), list(logger.filters),
                      logger.propagate))
    yield
    for logger, level, disabled, handlers, filters, propagate in saved:
        logger.setLevel(level)  # setLevel, not .level: it also clears the isEnabledFor cache
        logger.disabled = disabled
        logger.handlers[:] = handlers
        logger.filters[:] = filters
        logger.propagate = propagate


def config(account="synthetic-live", **over):
    cfg = candidate_config(account)
    cfg.update(over)
    return cfg


def offline():
    return httpx.Client(transport=httpx.MockTransport(lambda request: pytest.fail("network")))


def token_response():
    return httpx.Response(200, json=envelope({"access_token": "a", "refresh_token": "r", "expires_in": 1200,
                                              "token_type": "bearer"}))


# -- selection ---------------------------------------------------------------------------

def test_an_explicit_v2_wires_the_v2_classes():
    cfg = config(broker_api="v2")
    validate_config(cfg)
    assert live.broker_api(cfg) == "v2"
    with offline() as http:
        client, broker = live.connect(cfg, http, "fictional", "fictional")
        assert type(client) is NoReplayIOLClient and type(broker) is IOLExecutionBroker
        assert type(live.market(cfg, client, None)) is IOLMarket


@pytest.mark.parametrize("over", [{}, {"broker_api": "iolapi"}])
def test_the_default_and_iolapi_wire_the_new_classes_over_the_session_client(over):
    cfg = config(**over)
    validate_config(cfg)
    assert live.broker_api(cfg) == DEFAULT_BROKER_API == "iolapi"
    with offline() as http:
        client, broker = live.connect(cfg, http, "fictional", "fictional")
        assert type(client) is IOLApiClient and type(broker) is IOLApiExecutionBroker
        assert broker.client is client and client._http is http and client.auth._http is http
        assert type(live.market(cfg, client, None)) is IOLApiMarket


def test_the_token_is_renewed_a_full_cycle_plus_slack_before_expiry():
    cfg = config(broker_api="iolapi")
    with offline() as http:
        client, _ = live.connect(cfg, http, "fictional", "fictional")
    assert client.auth.refresh_margin == live.refresh_margin(cfg) == 300 + live.REFRESH_SLACK_SECONDS
    assert live.refresh_margin({}) == live.refresh_margin(cfg)  # 300 s is also the default poll
    assert live.refresh_margin({"poll_seconds": 60}) == 60 + live.REFRESH_SLACK_SECONDS


@pytest.mark.parametrize("value", ["v3", "IOLAPI", None, 2, ["iolapi"]])
def test_an_unknown_api_is_refused_and_never_read_as_v2(value):
    with pytest.raises(ValueError, match="broker API"):
        validate_config(config(broker_api=value))
    with pytest.raises(ExecutionBlocked, match="Unsupported broker API"):
        live.broker_api({"broker_api": value})
    with offline() as http, pytest.raises(ExecutionBlocked, match="Unsupported broker API"):
        live.connect(config(broker_api=value), http, "fictional", "fictional")
    with pytest.raises(ExecutionBlocked, match="Unsupported broker API"):
        live.market(config(broker_api=value), FakeMarketClient(), None)


@pytest.mark.parametrize("over,expected", [
    ({"broker_api": "iolapi"}, False),
    ({"broker_api": "iolapi", "count_trades_from_shares": False}, False),
    ({"broker_api": "iolapi", "count_trades_from_shares": True}, True),
])
def test_the_trade_count_from_shares_reaches_the_market_only_when_opted_in(over, expected):
    cfg = config(**over)
    validate_config(cfg)
    market = live.market(cfg, FakeMarketClient(), None)
    assert type(market) is IOLApiMarket and market.count_trades_from_shares is expected
    assert ("cantidadOperaciones" in market.quote("AAA")) is expected


@pytest.mark.parametrize("shares", [False, True])
def test_the_live_market_still_refuses_a_minimum_quantity_above_one(shares):
    market = live.market(config(broker_api="iolapi", count_trades_from_shares=shares), FakeMarketClient(10), None)
    payload = market.quote("AAA")
    assert payload["laminaMinima"] == 10
    with pytest.raises(ValueError, match="^unsupported_currency_settlement_units$"):
        validate_quote(payload, "AAA", RECEIVED, max_age=60, max_spread=0.05)


def test_connect_hands_the_book_to_the_readers_so_old_orders_are_found():
    today = art_today()
    old = dated_order("L-old", "770311", today - timedelta(days=45), symbol="QA0")
    recent = dated_order("L-new", "770312", today - timedelta(days=1), symbol="QA1")
    iol = DatedIOL([old, recent])

    def handler(request):
        if request.url.path == "/auth/token":
            return token_response()
        p = request.url.params
        start, end = date.fromisoformat(p["start_date"]), date.fromisoformat(p["end_date"])
        if request.url.path == OPS:
            return listing(iol.operations(start, end, transaction_id=p.get("transaction_id")))
        return listing(iol.activities(start, end))
    cfg = config(broker_api="iolapi")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        _, broker = live.connect(cfg, http, "fictional", "fictional", book=book(old, recent))
        broker.prove_account()
        view = broker.order("770311")
    assert (view.broker_id, view.status, view.account_id) == ("770311", "filled", cfg["account_id"])


# -- logging -----------------------------------------------------------------------------

@pytest.fixture
def captured():
    """Every record that reaches the root logger, at DEBUG, formatted."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setLevel(logging.DEBUG)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    logging.getLogger("argbot").setLevel(logging.NOTSET)  # restored by restore_loggers
    try:
        yield stream
    finally:
        root.removeHandler(handler)
        root.setLevel(level)


def look_up_one_order():
    """One order lookup through a real httpx client, plus an httpcore debug line."""
    client, http = client_for(lambda request: listing([]))
    with http:
        client.operations(DAY, DAY, transaction_id=NUMBERS[0], state="all", country="AR")
    logging.getLogger("httpcore.http11").debug("send_request_headers.started %s", NUMBERS[0])


def test_live_silences_the_http_libraries_and_the_new_api_client(captured):
    stream = captured
    for name in live.API_LOGGERS + ("httpcore.http11",):  # as a fresh process starts
        logging.getLogger(name).setLevel(logging.NOTSET)
        logging.getLogger(name).disabled = False
    look_up_one_order()
    before = stream.getvalue()
    # The leak is real: httpx logs the whole URL at INFO, transaction_id included.
    assert "transaction_id=" + NUMBERS[0] in before
    assert f"GET {OPS} -> 200" in before and "httpcore.http11 DEBUG" in before
    stream.seek(0)
    stream.truncate()

    live.silence_api_loggers()
    look_up_one_order()
    for name in live.API_LOGGERS:
        logging.getLogger(name).warning("warning about %s", NUMBERS[0])
    logging.getLogger("argbot.brokers.iol.auth_events").warning(
        "New API refresh refused (HTTP 401, refused): fallback password login 1")
    after = stream.getvalue()
    assert NUMBERS[0] not in after and OPS not in after
    assert "fallback password login 1" in after  # session events stay visible
    for name in live.API_LOGGERS:
        logger = logging.getLogger(name)
        assert logger.disabled and logger.level >= logging.WARNING
    # httpcore logs from child loggers with no level of their own: they inherit the floor.
    assert not logging.getLogger("httpcore.http11").isEnabledFor(logging.INFO)
    assert {"httpx", "httpcore", "argbot.brokers.iol.iolapi"} <= set(live.API_LOGGERS)
    assert "argbot.brokers.iol.auth_events" not in live.API_LOGGERS


# -- run_live_iol, offline -----------------------------------------------------------------

def recent_order():
    created = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    return book_order("L1", NUMBERS[0], created, state="cancelled")


def wire(tmp_path, monkeypatch, respond, *, orders=None, account=None, prepared=True, **over):
    """Everything run_live_iol touches besides the broker, offline. Returns the config
    path, the state folder and the log of candidate and reconciliation calls."""
    cfg = config(account or f"synthetic-live:{tmp_path}", **over)
    path = tmp_path / "strategy.json"
    path.write_text(json.dumps(cfg), encoding="utf-8")
    state = tmp_path / "state"
    if prepared:
        ExecutionController.prepare(state, cfg["account_id"], cash=cfg["assigned_capital"],
                                    fee_reserve=cfg["fee_reserve"])
    if orders:
        file = state / "execution-state.json"
        data = json.loads(file.read_text(encoding="utf-8"))["state"]
        data["orders"] = orders
        ExecutionController._write(file, data)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("real socket"))
    monkeypatch.setattr(httpx, "HTTPTransport", lambda **k: httpx.MockTransport(respond))
    monkeypatch.setattr(ntp, "measure_clock", lambda *a, **k: {
        "checked_at": datetime.now(timezone.utc).isoformat(), "source": "synthetic",
        "offsets_seconds": [0.1, 0.2, 0.1]})
    monkeypatch.setattr(logging_config, "configure_live_logging", lambda *a, **k: None)
    calls = []

    class StubCandidate:
        def __init__(self, controller, market, cfg, **kw):
            calls.append(("candidate", type(controller.broker).__name__, type(market).__name__))

        def start_session(self, *a, **k):
            calls.append("start_session")

        def run_session(self, **k):
            calls.append("run_session")

    real = ExecutionController.reconcile

    def reconcile(self):
        calls.append("reconcile")
        return real(self)
    monkeypatch.setattr(candidate, "Candidate", StubCandidate)
    monkeypatch.setattr(ExecutionController, "reconcile", reconcile)
    return path, state, calls


def run(path, state, environ=ENV):
    live.run_live_iol(path, state, environ=dict(environ), ask=lambda prompt: live.CONFIRMATION,
                      interactive=True, today=DAY)


def budget_of(state):
    return json.loads((state / "execution-state.json").read_text(encoding="utf-8"))["state"]["http_budget"]


def live_messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.name == "argbot.live" and r.levelno == level]


def test_the_gates_still_refuse_an_iolapi_configuration(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    path, state, calls = wire(tmp_path, monkeypatch, lambda request: pytest.fail("network"), broker_api="iolapi")
    monkeypatch.setattr(ntp, "measure_clock", lambda *a, **k: pytest.fail("clock read before the gates"))
    attempts = [dict(environ={k: v for k, v in ENV.items() if k != "LIVE_TRADING"}),
                dict(environ=dict(ENV, LIVE_TRADING="TRUE")),
                dict(environ=ENV, ask=lambda prompt: "yes"),
                dict(environ=ENV, interactive=False)]
    for attempt in attempts:
        kwargs = dict(ask=lambda prompt: live.CONFIRMATION, interactive=True, today=DAY)
        kwargs.update(attempt)
        with pytest.raises(live.LiveTradingDisabled):
            live.run_live_iol(path, state, **kwargs)
    assert calls == [] and not (state / "clock.json").exists()
    assert live_messages(caplog, logging.WARNING) == []  # the configuration was never read


@pytest.mark.parametrize("answer,reason", [
    ("empty", "order_not_found"),
    ("other", "order_mismatch"),
    ("error", "read_failed"),
])
def test_a_failed_proof_stops_before_any_reconciliation_or_order(tmp_path, monkeypatch, caplog, answer, reason):
    caplog.set_level(logging.DEBUG)
    order = recent_order()
    seen = []

    def respond(request):
        seen.append((request.method, request.url.path))
        assert request.url.host != V2_HOST
        if request.url.path == "/auth/token":
            return token_response()
        if answer == "error":
            return httpx.Response(503, text="account 900001 order " + NUMBERS[0])
        return listing([] if answer == "empty" else [row_for(order, symbol="ZZZ", status="cancelled")])
    path, state, calls = wire(tmp_path, monkeypatch, respond, orders=book(order), broker_api="iolapi")
    with pytest.raises(AccountNotProven) as caught:
        run(path, state)
    assert caught.value.reason == reason
    assert calls == [("candidate", "IOLApiExecutionBroker", "IOLApiMarket"), "start_session"]
    # A login and one proof lookup at most: no account read, no order, nothing from v2.
    assert seen == [("POST", "/auth/token"), ("GET", OPS)]
    errors = live_messages(caplog, logging.ERROR)
    assert len(errors) == 1 and reason in errors[0]
    texts = [str(caught.value), repr(caught.value)] + [r.getMessage() for r in caplog.records]
    assert not [t for t in texts if any(secret in t for secret in SECRETS)]


def test_the_proof_passes_before_the_first_reconciliation(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    order = recent_order()
    seen = []

    def respond(request):
        assert request.url.host != V2_HOST  # recent orders prove the account: v2 is not asked
        path = request.url.path
        proof = path == OPS and "transaction_id" in request.url.params
        seen.append("proof" if proof else path)
        if path == "/auth/token":
            return token_response()
        if proof:
            assert request.url.params["transaction_id"] == NUMBERS[0]
            return listing([row_for(order, status="cancelled")])
        if path == OPS:
            assert request.url.params["state"] == "pending"
            return listing([])
        if path == BALANCES:
            return httpx.Response(200, json=envelope(balances(t0="100000", t1="0")))
        if path == POSITIONS:
            return httpx.Response(200, json=envelope(positions()))
        raise AssertionError("unexpected request")
    path, state, calls = wire(tmp_path, monkeypatch, respond, orders=book(order), broker_api="iolapi")
    run(path, state)
    assert calls == [("candidate", "IOLApiExecutionBroker", "IOLApiMarket"), "start_session", "reconcile",
                     "run_session"]
    assert seen == ["/auth/token", "proof", BALANCES, POSITIONS, OPS]
    counter = budget_of(state)
    # The configured v2-sized budget (4000 / 400) doubled for the new API.
    assert (counter["total"], counter["reserve"], counter["used"], counter["password_grants"]) == (8000, 800, 5, 1)
    warnings = live_messages(caplog, logging.WARNING)
    assert warnings == [live.IOLAPI_KNOWN_LIMITS]
    assert "Known limits" in warnings[0] and "T+1" in warnings[0] and "partly filled" in warnings[0]
    assert "experimental" not in warnings[0].lower()
    assert not [r for r in caplog.records if NUMBERS[0] in r.getMessage()]  # httpx stayed silent


# -- a state without recent finished orders: one read-only v2 identity check ----------------

def v2_account(number):
    return {"cuentas": [{"numero": number, "tipo": "inversion_Argentina_Pesos", "moneda": "peso_Argentino",
                         "estado": "operable", "saldos": []}]}


def v2_token():
    return httpx.Response(200, json={"access_token": "v2-access-secret", "refresh_token": "v2-refresh-secret",
                                     "expires_in": 1200, "token_type": "bearer"})


def v2_responder(number, seen, v2=None):
    """Both APIs for an account with no order yet. `v2` replaces v2's answers."""
    def respond(request):
        path = request.url.path
        seen.append((request.url.host, request.method, path))
        if request.url.host == V2_HOST:
            changed = v2(request) if v2 else None
            if changed is not None:
                return changed
            if (request.method, path) == ("POST", "/token"):
                return v2_token()
            if (request.method, path) == ("GET", "/api/v2/estadocuenta"):
                assert request.headers["Authorization"] == "bearer v2-access-secret"
                return httpx.Response(200, json=v2_account(number))
            raise AssertionError("unexpected v2 request")
        if path == "/auth/token":
            return token_response()
        if path == BALANCES:
            return httpx.Response(200, json=envelope(balances(t0="100000", t1="0")))
        if path == POSITIONS:
            return httpx.Response(200, json=envelope(positions()))
        if path == OPS and request.url.params["state"] == "pending":
            return listing([])
        raise AssertionError("unexpected request")
    return respond


def old_order(days=31):
    created = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    return book_order("L1", NUMBERS[0], created, state="cancelled")


V2_CHECK = [(V2_HOST, "POST", "/token"), (V2_HOST, "GET", "/api/v2/estadocuenta")]
IOLAPI_START = [("POST", "/auth/token"), ("GET", BALANCES), ("GET", POSITIONS), ("GET", OPS)]


@pytest.mark.parametrize("case", ["new_folder", "no_orders", "old_order"])
def test_a_state_without_recent_orders_starts_after_a_matching_v2_check(tmp_path, monkeypatch, caplog, case):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("IOL_ENV", "sandbox")  # live ignores it: v2's production host is used
    number, seen = f"900001-{tmp_path}", []
    path, state, calls = wire(tmp_path, monkeypatch, v2_responder(number, seen), prepared=case != "new_folder",
                              orders=book(old_order()) if case == "old_order" else None,
                              account=ACCOUNT_PREFIX + number, broker_api="iolapi")
    checked_before_the_candidate = []
    stub = candidate.Candidate

    def build(*args, **kwargs):
        checked_before_the_candidate.append(list(seen))
        return stub(*args, **kwargs)
    monkeypatch.setattr(candidate, "Candidate", build)
    assert (state / "execution-state.json").exists() is (case != "new_folder")
    run(path, state)
    assert checked_before_the_candidate == [V2_CHECK]
    assert seen[:2] == V2_CHECK and [r[1:] for r in seen[2:]] == IOLAPI_START
    assert V2_HOST not in [host for host, _, _ in seen[2:]]
    assert calls == [("candidate", "IOLApiExecutionBroker", "IOLApiMarket"), "start_session", "reconcile",
                     "run_session"]
    counter = budget_of(state)
    assert (counter["used"], counter["password_grants"]) == (6, 2)  # v2's two requests are counted too

    # Nothing about the check is saved, so the next session of the same state repeats it.
    first = saved(state)
    seen.clear()
    run(path, state)
    assert seen[:2] == V2_CHECK
    second = saved(state)
    assert set(first) == set(second) and first["orders"] == second["orders"]
    assert set(first) - {"http_budget"} == plain_state_keys(tmp_path, monkeypatch)
    assert set(first["http_budget"]) == {"day", "total", "reserve", "used", "market_data", "password_grants"}
    texts = [r.getMessage() for r in caplog.records] + [json.dumps(first)]
    assert not [t for t in texts if any(s in t for s in SECRETS[1:] + V2_SECRETS)]


def saved(state):
    return json.loads((state / "execution-state.json").read_text(encoding="utf-8"))["state"]


def plain_state_keys(tmp_path, monkeypatch):
    """The keys of a state proven by its own recent order: a v2 check must add none."""
    folder = tmp_path / "plain"
    folder.mkdir()
    order = recent_order()

    def respond(request):
        assert request.url.host != V2_HOST
        path = request.url.path
        if path == "/auth/token":
            return token_response()
        if path == OPS:
            return listing([row_for(order, status="cancelled")] if "transaction_id" in request.url.params else [])
        return httpx.Response(200, json=envelope(balances(t0="100000", t1="0") if path == BALANCES
                                                 else positions()))
    path, state, _ = wire(folder, monkeypatch, respond, orders=book(order), broker_api="iolapi")
    run(path, state)
    return set(saved(state)) - {"http_budget"}


def refuse_network(request):
    raise httpx.ConnectError("offline 900001 fictional-pass", request=request)


def at(path, answer):
    return lambda request: answer(request) if request.url.path == path else None


LEAKY = "account 900001 order " + NUMBERS[0] + " fictional-user fictional-pass v2-access-secret"


@pytest.mark.parametrize("v2,reason", [
    (at("/token", lambda r: httpx.Response(400, text=LEAKY)), "v2_check_failed"),
    (at("/token", lambda r: httpx.Response(503, text=LEAKY)), "v2_check_failed"),
    (at("/token", lambda r: httpx.Response(200, text=LEAKY)), "v2_check_failed"),
    (at("/token", refuse_network), "v2_check_failed"),
    (at("/api/v2/estadocuenta", lambda r: httpx.Response(401, text=LEAKY)), "v2_check_failed"),
    (at("/api/v2/estadocuenta", lambda r: httpx.Response(503, text=LEAKY)), "v2_check_failed"),
    (at("/api/v2/estadocuenta", lambda r: httpx.Response(200, text=LEAKY)), "v2_check_failed"),
    (at("/api/v2/estadocuenta", lambda r: httpx.Response(200, json={"cuentas": []})), "v2_check_failed"),
    (at("/api/v2/estadocuenta", refuse_network), "v2_check_failed"),
    (at("/api/v2/estadocuenta", lambda r: httpx.Response(200, json=v2_account("9000012"))), "v2_account_mismatch"),
])
@pytest.mark.parametrize("stale", [False, True])
def test_a_failed_or_mismatched_v2_check_stops_before_the_candidate(tmp_path, monkeypatch, caplog, v2, reason, stale):
    caplog.set_level(logging.DEBUG)
    number, seen = f"900001-{tmp_path}", []
    path, state, calls = wire(tmp_path, monkeypatch, v2_responder(number, seen, v2),
                              orders=book(old_order()) if stale else None,
                              account=ACCOUNT_PREFIX + number, broker_api="iolapi")
    before = saved(state)
    with pytest.raises(AccountNotProven) as caught:
        run(path, state)
    assert caught.value.reason == reason and caught.value.__cause__ is None
    assert calls == [] and seen and {host for host, _, _ in seen} == {V2_HOST}  # the new API got nothing
    assert {(m, p) for _, m, p in seen} <= {r[1:] for r in V2_CHECK}  # a login and the account read only
    after = saved(state)
    assert after.pop("http_budget")["used"] == len(seen)
    for ledger in (before, after):  # each counted request is one commit
        del ledger["revision"], ledger["events"]
    assert after == before
    errors = live_messages(caplog, logging.ERROR)
    assert len(errors) == 1 and reason in errors[0] and "{" not in errors[0]
    texts = [str(caught.value), repr(caught.value)] + [r.getMessage() for r in caplog.records]
    assert not [t for t in texts if any(s in t for s in SECRETS + V2_SECRETS)]


def test_every_proof_reason_has_its_explanation():
    assert set(live.IOLAPI_PROOF_HELP) == PROOF_REASONS


@pytest.mark.parametrize("missing", ["IOL_USERNAME", "IOL_PASSWORD"])
def test_missing_new_api_credentials_stop_before_the_clock_and_any_request(tmp_path, monkeypatch, missing):
    path, state, calls = wire(tmp_path, monkeypatch, lambda request: pytest.fail("network"), broker_api="iolapi")
    monkeypatch.setattr(ntp, "measure_clock", lambda *a, **k: pytest.fail("clock read before the check"))
    with pytest.raises(ExecutionBlocked, match="IOL_USERNAME and IOL_PASSWORD"):
        run(path, state, {k: v for k, v in ENV.items() if k != missing})
    with pytest.raises(ExecutionBlocked, match="IOL_USERNAME and IOL_PASSWORD"):
        run(path, state, dict(ENV, **{missing: ""}))
    assert calls == [] and not (state / "clock.json").exists()


def test_an_unloadable_new_api_adapter_stops_the_session_without_falling_back(tmp_path, monkeypatch):
    path, state, calls = wire(tmp_path, monkeypatch, lambda request: pytest.fail("network"), broker_api="iolapi")
    monkeypatch.setattr(ntp, "measure_clock", lambda *a, **k: pytest.fail("clock read before the check"))
    monkeypatch.setitem(sys.modules, "argbot.brokers.iol.iolapi_market", None)
    with pytest.raises(ExecutionBlocked, match="could not be loaded"):
        run(path, state)
    assert calls == [] and not (state / "clock.json").exists()


def test_a_new_folder_without_the_key_runs_on_iolapi(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    number, seen = f"900001-{tmp_path}", []
    path, state, calls = wire(tmp_path, monkeypatch, v2_responder(number, seen), prepared=False,
                              account=ACCOUNT_PREFIX + number)
    assert "broker_api" not in json.loads(path.read_text(encoding="utf-8"))
    run(path, state)
    assert seen[:2] == V2_CHECK and [r[1:] for r in seen[2:]] == IOLAPI_START
    assert calls == [("candidate", "IOLApiExecutionBroker", "IOLApiMarket"), "start_session", "reconcile",
                     "run_session"]
    assert (budget_of(state)["total"], budget_of(state)["reserve"]) == (8000, 800)
    assert live_messages(caplog, logging.WARNING) == [live.IOLAPI_KNOWN_LIMITS]


LIQUIDITY = {"since": "11:00", "min_trades_per_minute": 1.0}


@pytest.mark.parametrize("over,warned", [
    ({}, True),
    ({"broker_api": "iolapi"}, True),
    ({"count_trades_from_shares": False}, True),
    ({"count_trades_from_shares": True}, False),
    ({"broker_api": "v2"}, False),
])
def test_startup_warns_about_entry_liquidity_without_a_trade_count(tmp_path, monkeypatch, caplog, over, warned):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("IOL_USERNAME", "fictional-user")
    monkeypatch.setenv("IOL_PASSWORD", "fictional-pass")
    path, state, _ = wire(tmp_path, monkeypatch, lambda request: httpx.Response(503, text="unavailable"),
                          entry_liquidity=LIQUIDITY, **over)
    with pytest.raises((AccountNotProven, IOLAuthError)):  # a warning only: the session goes on to its login
        run(path, state)
    assert budget_of(state)["used"] > 0
    messages = [m for m in live_messages(caplog, logging.WARNING) if m != live.IOLAPI_KNOWN_LIMITS]
    assert len(messages) == warned and all("entry_liquidity" in m and "NO entry" in m for m in messages)


def test_an_explicit_v2_still_runs_on_v2(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("IOL_USERNAME", "fictional-user")
    monkeypatch.setenv("IOL_PASSWORD", "fictional-pass")
    seen = []

    def respond(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(503, text="unavailable")
    path, state, calls = wire(tmp_path, monkeypatch, respond, broker_api="v2")
    with pytest.raises(IOLAuthError):
        run(path, state)
    assert seen == [("POST", "/token")]  # v2's login, and nothing of the new API
    assert calls == []  # v2 checks its account before building the candidate
    assert (budget_of(state)["total"], budget_of(state)["reserve"]) == (4000, 400)
    assert live_messages(caplog, logging.WARNING) == []
