"""An offline session on the experimental new API (broker_api "iolapi"), end to end.

The pieces `argbot live` assembles for iolapi (connect, market, the account proof, the
request budget and the send guard) and the real Candidate run against SyntheticNewAPI
over httpx.MockTransport, on the simulator's clock: login, account proof, quotes, one
buy whose charges post late, a stop sale and the reconciliations between them. The
book is seeded with one finished order the simulator knows by its number, so the proof
can pass (a fresh book cannot be proven: the documented limit of the adapter).

No socket, no credentials, no real order. Every symbol, account, order number and
amount here is invented.
"""
import json
import logging
import math
import socket
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from test_iolapi_live import restore_loggers  # autouse: silence_api_loggers is process-wide
from test_operational_candidate import config as candidate_config
from argbot import live
from argbot.brokers.iol.budget import BudgetTransport, SessionBudget, session_limits
from argbot.brokers.iol.exceptions import IOLAuthRejectedError
from argbot.brokers.iol.iolapi import (BASE_URL, IOLApiAuth, IOLApiClient, IOLApiExecutionBroker,
                                       IOLApiResponseError, idempotency_key)
from argbot.brokers.iol.iolapi_market import IOLApiMarket
from argbot.brokers.iol.iolapi_readers import AccountNotProven, holdings, same_order, t1_cash
from argbot.brokers.iol.iolapi_simulated import ART, BALANCES, OPS, POSITIONS, SyntheticNewAPI
from argbot.execution import ExecutionController
from argbot.market import quote as validate_quote
from argbot.sessions import trading_day_before
from argbot.strategy.candidate import Candidate, session_end

# A Wednesday of a reviewed calendar year (the candidate refuses other years), at the
# first entry window of the example configuration.
START = datetime(2026, 9, 30, 11, 20, tzinfo=ART)
USER, PASSWORD = "synthetic-user", "synthetic-pass"
SEED = "770001"  # the book's earlier order, finished the day before
SEEDED_AT = datetime(2026, 9, 29, 14, 0, tzinfo=timezone.utc)


def simulator():
    api = SyntheticNewAPI(START, username=USER, password=PASSWORD)
    api.listing("AAA", 90)
    api.listing("CCC", 90, minimum=10)  # its quotes are refused, so it is never traded
    return api


def session_config(tmp_path):
    cfg = candidate_config(f"synthetic-iolapi:{tmp_path}")
    cfg.update(universe=["AAA", "CCC"], cedears=[], broker_api="iolapi")
    return cfg


def prepare(tmp_path, cfg, api, *, seed=True):
    """A new state folder; with `seed`, one finished order in the book and at the simulator."""
    state = tmp_path / "state"
    ExecutionController.prepare(state, cfg["account_id"], cash=cfg["assigned_capital"],
                                fee_reserve=cfg["fee_reserve"])
    if seed:
        order = {"local_id": "L-seed", "symbol": "ZZZ", "side": "BUY", "quantity": 10, "limit": "100",
                 "state": "cancelled", "filled": 0, "gross": "0", "fees": "0", "hold": "0",
                 "created_at": SEEDED_AT.isoformat(), "broker_id": SEED}
        file = state / "execution-state.json"
        data = json.loads(file.read_text(encoding="utf-8"))["state"]
        data["orders"] = {order["local_id"]: order}
        ExecutionController._write(file, data)
        api.seed_finished_order(SEED, "ZZZ", "BUY", 10, "100", SEEDED_AT)
    return state


@contextmanager
def session(cfg, state, api):
    """What run_live_iol builds for iolapi, over the simulator and on its clock."""
    day = api.today()
    end = session_end(cfg)
    with ExecutionController(state, cfg["account_id"], None) as controller:
        budget = SessionBudget(controller, day, *session_limits(cfg), now=api.clock)
        transport = BudgetTransport(httpx.MockTransport(api.handle), budget,
                                    before_send=lambda r: live.guard_request(r, controller, day, now=api.clock(),
                                                                             quote_now=api.clock, end=end))
        with httpx.Client(transport=transport, timeout=25, follow_redirects=False) as http:
            client, controller.broker = live.connect(cfg, http, USER, PASSWORD, book=controller.state["orders"])
            readers = controller.broker.read_order.__self__
            assert controller.broker._prove_account.__self__ is readers
            # live's readers date their lookups by the real Argentine date; here, the simulator's.
            readers.today = api.today
            yield controller, client, budget, readers


def admit(bot, api):
    day = api.today()
    bot.start_session(day, trading_day_before(day), clock_evidence={
        "session": day.isoformat(), "checked_at": api.now.isoformat(), "samples": 3, "offset_seconds": "0.1",
        "source": "synthetic_not_an_ntp_measurement"})


def diagnostics(bot, controller, api):
    return {"incidents": bot.runtime["incidents"], "exclusions": bot.runtime["exclusions"],
            "reconciliation": controller.state["last_reconciliation"], "unexpected": api.unexpected,
            "writes": api.writes}


# -- the simulator on its own --------------------------------------------------------

def test_the_simulator_answers_in_the_shapes_the_adapter_reads():
    api = simulator()
    api.seed_finished_order(SEED, "ZZZ", "BUY", 10, "100", SEEDED_AT)
    previous = trading_day_before(api.today())
    with httpx.Client(transport=httpx.MockTransport(api.handle)) as http:
        client = IOLApiClient(IOLApiAuth(USER, PASSWORD, http_client=http), http)
        market = IOLApiMarket(client)
        cot = validate_quote(market.quote("AAA"), "AAA", api.now, max_age=90, max_spread=0.025)
        assert (cot["bid"], cot["ask"], cot["ultimoPrecio"]) == ("89.9", "90.1", 90.0)
        assert "cantidadOperaciones" not in cot  # off by default: the new API has no trade count
        with pytest.raises(ValueError, match="^unsupported_currency_settlement_units$"):
            validate_quote(market.quote("CCC"), "CCC", api.now, max_age=90, max_spread=0.025)
        rows, excluded = market.history(["AAA"], api.today(), previous)
        assert excluded == {} and len(rows["AAA"]) == 41
        assert rows["AAA"][-1]["fecha"] == previous and rows["AAA"][-1]["cierre"] == 91
        assert t1_cash(client.balances()) == Decimal("100000") and holdings(client.positions()) == {}
        (row,) = client.operations(previous, api.today(), transaction_id=SEED, state="all", country="AR")
        assert same_order(row, {"broker_id": SEED, "symbol": "ZZZ", "side": "BUY", "quantity": 10, "limit": "100"})
        # Outside its booked date, and not pending: the lists filter as the adapter expects.
        assert client.operations(api.today(), api.today(), transaction_id=SEED, state="all", country="AR") == []
        assert client.operations(previous, api.today(), state="pending", country="AR") == []
    assert api.logins == ["password"] and api.unexpected == [] and api.lookups == [SEED, SEED]


def test_the_simulator_refuses_a_replay_a_missing_token_and_a_wrong_password():
    api = simulator()
    with httpx.Client(transport=httpx.MockTransport(api.handle)) as http:
        assert http.get(BASE_URL + BALANCES).status_code == 401
        with pytest.raises(IOLAuthRejectedError):
            IOLApiAuth(USER, "not-the-password", http_client=http).headers()
        client = IOLApiClient(IOLApiAuth(USER, PASSWORD, http_client=http), http)
        body = {"symbol": "AAA", "market_id": "BCBA", "side": "buy", "order_type": "limit", "quantity": 1,
                "limit_price": 89.9, "due_date": api.today().isoformat(), "settlement_term": "T1"}
        key = idempotency_key("W1")
        number = client.place_order(body, key)["order_id"]
        assert number == "770101"
        with pytest.raises(IOLApiResponseError) as replay:
            client.place_order(body, key)
        assert replay.value.status_code == 409  # a resend shows up; it never becomes a second order
        with pytest.raises(IOLApiResponseError) as old:
            client.place_order(dict(body, due_date=trading_day_before(api.today()).isoformat()), idempotency_key("W2"))
        assert old.value.status_code == 422
        broker = IOLApiExecutionBroker(client, read_order=lambda c, n: None, read_account=lambda c: None)
        broker.cancel(number)  # the answer echoes the number with cancelled: true
        assert api.orders[number]["status"] == "cancelled"
        with pytest.raises(IOLApiResponseError):
            broker.cancel(number)
    assert [w[:2] for w in api.writes] == [("POST", number), ("DELETE", number)]
    assert api.logins == ["password"] and api.unexpected == []


# -- a whole session --------------------------------------------------------------------

def test_a_fresh_book_is_not_proven_and_nothing_is_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("real socket"))
    cfg = session_config(tmp_path)
    api = simulator()
    state = prepare(tmp_path, cfg, api, seed=False)
    with session(cfg, state, api) as (controller, client, budget, readers):
        with pytest.raises(AccountNotProven) as caught:
            live.prove_account(cfg, controller.broker)
        assert caught.value.reason == "no_recent_orders"
        assert controller.reconcile() is False and controller.failure == "AccountNotProven"
    assert api.calls == [] and api.writes == []  # not even a login


def test_an_offline_iolapi_session_proves_the_account_buys_and_stops_out(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: pytest.fail("real socket"))
    cfg = session_config(tmp_path)
    api = simulator()
    state = prepare(tmp_path, cfg, api)
    live.silence_api_loggers()
    with session(cfg, state, api) as (controller, client, budget, readers):
        bot = Candidate(controller, live.market(cfg, client, budget), cfg, clock=api.clock)
        admit(bot, api)
        # As run_live_iol: admission, then the proof, then the first reconciliation.
        live.prove_account(cfg, controller.broker)
        assert controller.reconcile() is True, diagnostics(bot, controller, api)
        assert readers.proof is True
        assert api.calls == [("POST", "/auth/token"), ("GET", "/broker/market-data/AAA/bars"),
                             ("GET", "/broker/market-data/CCC/bars"), ("GET", OPS), ("GET", BALANCES),
                             ("GET", POSITIONS), ("GET", OPS)]
        assert api.lookups == [SEED]

        def codes():
            return [i["code"] for i in bot.runtime["incidents"]]

        # 11:20, the first entry window: one buy at the bid.
        bot.cycle()
        assert codes() == [], diagnostics(bot, controller, api)
        assert [w[0] for w in api.writes] == ["POST"] and api.writes[0][2] == "BUY"
        bought = api.writes[0][1]
        assert bought != SEED and api.orders[bought]["symbol"] == "AAA"
        assert api.orders[bought]["limit"] == Decimal("89.9") and api.orders[bought]["quantity"] > 0
        (local,) = [k for k, o in controller.state["orders"].items() if o["broker_id"] == bought]
        assert controller.state["orders"][local]["state"] == "open"
        assert bot.runtime["exclusions"]["CCC"] == "unsupported_currency_settlement_units"
        assert "cantidadOperaciones" not in bot.runtime["quotes"]["AAA"]

        # 11:25: it filled, but its charges are not posted yet. The order is set aside.
        api.now += timedelta(minutes=5)
        api.fill(bought, post_charges=False)
        bot.cycle()
        assert controller.exits_only and codes() == ["ValueError"], diagnostics(bot, controller, api)
        assert controller.state["orders"][local]["state"] == "open" and not controller.state["positions"]

        # 11:30: the charges posted. The order closes and the position is booked.
        api.now += timedelta(minutes=5)
        api.post_charges(bought)
        bot.cycle()
        assert codes() == ["ValueError"], diagnostics(bot, controller, api)
        order = controller.state["orders"][local]
        assert (order["state"], order["filled"]) == ("filled", api.orders[bought]["quantity"])
        assert Decimal(order["fees"]) == sum(api.orders[bought]["fees"]) > 0
        position = controller.state["positions"]["AAA"]
        assert position["quantity"] == api.positions["AAA"] == api.orders[bought]["quantity"]
        assert Decimal(controller.state["cash"]) == api.cash
        stop = position["swing"]["stop_nivel"]
        assert 0 < stop < 90

        # Under the stop: three confirmations, one per round, then the sale at the bid.
        api.set_price("AAA", math.floor(stop) - 1)
        for _ in range(3):
            api.now += timedelta(minutes=5)
            bot.cycle()
        assert codes() == ["ValueError"], diagnostics(bot, controller, api)
        assert [w[0] for w in api.writes] == ["POST", "POST"] and api.writes[1][2] == "SELL"
        sold = api.writes[1][1]
        assert api.orders[sold]["quantity"] == position["quantity"]
        assert api.orders[sold]["limit"] == Decimal(math.floor(stop) - 1) - Decimal("0.10")

        # 11:50: the sale filled with its charges; the next round reconciles it.
        api.now += timedelta(minutes=5)
        api.fill(sold)
        bot.cycle()
        assert codes() == ["ValueError"], diagnostics(bot, controller, api)
        final = controller.state
        assert [o["state"] for o in final["orders"].values() if o["broker_id"] == sold] == ["filled"]
        assert "AAA" not in final["positions"] and not api.positions.get("AAA")
        assert Decimal(final["cash"]) == api.cash < Decimal("100000")
        assert final["last_reconciliation"]["ok"] is True
        assert final["strategy"]["closed_today"] == 1
        counter = final["http_budget"]
        # The configured v2-sized budget (4000 / 400), doubled for the new API.
        assert (counter["total"], counter["reserve"]) == (8000, 800)
        assert counter["used"] == api.requests and counter["password_grants"] == 1

    assert api.logins == ["password"] and api.unexpected == []
    assert len(api.keys) == 2 and all(api.keys.values())  # two keys, each placed once
    # No order number reached the logs, although lookups by number did happen.
    numbers = (SEED, bought, sold)
    assert set(numbers) <= set(api.lookups) and len(api.lookups) >= 3
    texts = [r.getMessage() for r in caplog.records]
    assert any("charges_not_posted" in t for t in texts)  # the capture works: the set-aside was logged
    assert not [t for t in texts if "transaction_id" in t or any(n in t for n in numbers)]
