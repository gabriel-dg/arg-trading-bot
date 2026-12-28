"""Switching a state's broker_api from v2 to the new API (iolapi).

The configuration hash ignores broker_api only, so a state that ran on v2 can continue
on iolapi. `argbot live` allows the change only between sessions with nothing at the
broker: every order finished, no session of the state started today and no position
held. It checks this before the clock check, the budget or any request, refuses with the
failed condition otherwise and records an allowed change. iolapi is the default of a
configuration, never of a state: without the broker_api key a v2 state is refused.

Offline: httpx.MockTransport, the v2 and new-API simulators, a stub candidate for the
live wiring. Every symbol, account, order number and amount here is invented.
"""
import hashlib
import json
import logging
from datetime import datetime, timezone

import httpx
import pytest

from test_iolapi_live import (BALANCES, DAY, POSITIONS, live_messages, recent_order, restore_loggers,  # noqa: F401
                              run, token_response, wire)
from test_iolapi_readers import NUMBERS, OPS, balances, book, book_order, envelope, listing, positions, row_for
from test_iolapi_session import PASSWORD, START, USER, admit, prepare, session, session_config
from test_operational_candidate import config as candidate_config
from argbot import live, ntp
from argbot.brokers.iol.adapter import NoReplayIOLClient
from argbot.brokers.iol.budget import BudgetTransport, SessionBudget, session_limits
from argbot.brokers.iol.exceptions import IOLAuthError
from argbot.brokers.iol.iolapi_simulated import SyntheticNewAPI
from argbot.brokers.iol.market import IOLMarket
from argbot.brokers.iol.simulated import SyntheticAPI, SyntheticAuth
from argbot.execution import ExecutionBlocked, ExecutionController
from argbot.paper_session import load_config
from argbot.sessions import trading_day_after, trading_day_before
from argbot.strategy.candidate import ART, Candidate, config_hash, config_hashes

AT = datetime(2027, 3, 10, 13, 0, tzinfo=timezone.utc)


def old_hash(cfg):
    """The configuration hash as released, before broker_api was ignored."""
    return hashlib.sha256(json.dumps(cfg, sort_keys=True, allow_nan=False).encode()).hexdigest()


def without_api(cfg):
    return {k: v for k, v in cfg.items() if k != "broker_api"}


def ledger(state):
    return json.loads((state / "execution-state.json").read_text(encoding="utf-8"))["state"]


def ran_on_v2(path, state, *, recorded=False, **changes):
    """Gives the prepared state the strategy record of a v2 session (no API recorded, as the
    first released states have, or with it when `recorded`) built from the config at `path` without broker_api, plus
    `changes` to the ledger. Returns the config.

    The config is read as `argbot live` reads it (load_config drops "_" keys such as the
    fixture's _note), so the seeded hash is the one a real v2 session would have stored."""
    cfg = load_config(path)
    file = state / "execution-state.json"
    data = ledger(state)
    data["strategy"] = {"config_hash": config_hash(without_api(cfg)),
                        "day": trading_day_before(DAY).isoformat()}
    if recorded:
        data["strategy"]["broker_api"] = "v2"
    data.update(changes)
    ExecutionController._write(file, data)
    return cfg


def proof_passes(order):
    """The new API's answers for a session whose proof and first reconciliation pass."""
    def respond(request):
        path = request.url.path
        if path == "/auth/token":
            return token_response()
        if path == OPS and "transaction_id" in request.url.params:
            return listing([row_for(order, status="cancelled")])
        if path == OPS:
            return listing([])
        if path == BALANCES:
            return httpx.Response(200, json=envelope(balances(t0="100000", t1="0")))
        if path == POSITIONS:
            return httpx.Response(200, json=envelope(positions()))
        raise AssertionError("unexpected request")
    return respond


# -- the hash ----------------------------------------------------------------------------

def test_released_hashes_are_unchanged_and_broker_api_is_ignored():
    for over in ({}, {"broker_api": "v2"}, {"broker_api": "iolapi"}):
        cfg = candidate_config("synthetic-account")
        cfg.update(over)
        assert config_hash(cfg) == old_hash(cfg)  # what a state stores is what it stored before
        # A state built with any broker_api matches the same settings with any other.
        for api in ({}, {"broker_api": "v2"}, {"broker_api": "iolapi"}):
            assert old_hash(dict(without_api(cfg), **api)) in config_hashes(cfg)


def test_any_other_key_still_changes_the_hash():
    cfg = candidate_config("synthetic-account")
    for changed in (dict(cfg, poll_seconds=cfg["poll_seconds"] + 60), dict(cfg, broker_api="iolapi", poll_seconds=1),
                    dict(cfg, session_end="18:00"), without_api(dict(cfg, assigned_capital="1"))):
        assert config_hash(cfg) not in config_hashes(changed)


def test_count_trades_from_shares_still_changes_the_hash():
    v2 = candidate_config("synthetic-account")
    iolapi = dict(v2, broker_api="iolapi")
    for shares in (True, False):  # even an explicit false: only the absent key matches v2
        assert config_hash(v2) not in config_hashes(dict(iolapi, count_trades_from_shares=shares))
    assert config_hash(dict(iolapi, count_trades_from_shares=False)) not in \
        config_hashes(dict(iolapi, count_trades_from_shares=True))
    assert config_hash(v2) in config_hashes(iolapi)


# -- the switch ----------------------------------------------------------------------------

def test_a_v2_state_switches_to_iolapi_and_the_change_is_recorded(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    order = recent_order()
    path, state, calls = wire(tmp_path, monkeypatch, proof_passes(order), orders=book(order), broker_api="iolapi")
    ran_on_v2(path, state)
    events = len(ledger(state)["events"])
    run(path, state)
    assert calls == [("candidate", "IOLApiExecutionBroker", "IOLApiMarket"), "start_session", "reconcile",
                     "run_session"]
    data = ledger(state)
    runtime = data["strategy"]
    assert runtime["broker_api"] == "iolapi"
    (change,) = runtime["broker_api_changes"]
    assert (change["from"], change["to"]) == ("v2", "iolapi")
    assert datetime.fromisoformat(change["at"]) <= datetime.now(timezone.utc)
    # The change is the first commit of the session, before the budget, with one event.
    (event,) = [e for e in data["events"] if "note" in e]
    assert event["note"] == {"broker_api_change": change} and event["revision"] == events + 1
    assert data["events"][events]["note"] == event["note"]
    assert data["http_budget"]["total"] == 8000  # then an iolapi session's budget
    warnings = live_messages(caplog, logging.WARNING)
    assert warnings[0] == live.IOLAPI_KNOWN_LIMITS and len(warnings) == 2
    assert "from v2 to iolapi" in warnings[1]


@pytest.mark.parametrize("changes,reason", [
    ({"orders": book(book_order("L1", NUMBERS[0], "2027-03-09T14:00:00+00:00", state="open"))},
     "1 order(s) of the state are not finished"),
    ({"http_budget": {"day": DAY.isoformat(), "total": 4000, "reserve": 400, "used": 3, "market_data": 2}},
     "a session of this state already started today"),
    ({"positions": {"AAA": {"quantity": 5, "cost": "450"}}}, "the bot holds 1 position(s)"),
    ({"strategy": {"config_hash": "0" * 64}}, "other settings changed too"),
])
def test_a_switch_is_refused_before_anything_is_sent_or_written(tmp_path, monkeypatch, changes, reason):
    path, state, calls = wire(tmp_path, monkeypatch, lambda request: pytest.fail("network"), broker_api="iolapi")
    ran_on_v2(path, state, **changes)
    monkeypatch.setattr(ntp, "measure_clock", lambda *a, **k: pytest.fail("clock read before the switch check"))
    before = (state / "execution-state.json").read_bytes()
    with pytest.raises(ExecutionBlocked, match="^broker_api changes from v2 to iolapi, refused: ") as caught:
        run(path, state)
    assert reason in str(caught.value) and "Nothing was sent and the state is unchanged." in str(caught.value)
    assert (state / "execution-state.json").read_bytes() == before
    assert calls == [] and not (state / "clock.json").exists()


def test_the_switch_records_only_a_change(tmp_path):
    cfg = candidate_config(f"synthetic-switch:{tmp_path}")
    state = tmp_path / "state"
    ExecutionController.prepare(state, cfg["account_id"], cash=cfg["assigned_capital"], fee_reserve=cfg["fee_reserve"])
    with ExecutionController(state, cfg["account_id"], None) as controller:
        live.switch_broker_api(controller, dict(cfg, broker_api="iolapi"), DAY, now=AT)
        assert "strategy" not in controller.state  # a new state: nothing to switch yet
        strategy = {"config_hash": config_hash(cfg), "day": None}
        controller.strategy_checkpoint(strategy, {})
        live.switch_broker_api(controller, dict(cfg, broker_api="v2"), DAY, now=AT)  # unrecorded means v2
        assert controller.state["strategy"] == strategy
        live.switch_broker_api(controller, dict(cfg, broker_api="iolapi"), DAY, now=AT)
        after = controller.state
        change = {"from": "v2", "to": "iolapi", "at": AT.isoformat()}
        assert after["strategy"] == dict(strategy, broker_api="iolapi", broker_api_changes=[change])
        assert after["events"][-1]["note"] == {"broker_api_change": change}
        for same in (dict(cfg, broker_api="iolapi"), cfg):  # the key may be left out: iolapi is the default
            live.switch_broker_api(controller, same, DAY, now=AT)
            assert controller.state == after  # already on iolapi: no second record


HELD = {"positions": {"AAA": {"quantity": 5, "cost": "450"}}}


@pytest.mark.parametrize("recorded", [False, True])
@pytest.mark.parametrize("changes", [
    {},
    HELD,
    {"http_budget": {"day": DAY.isoformat(), "total": 4000, "reserve": 400, "used": 3, "market_data": 2}},
])
def test_a_v2_state_without_the_key_is_refused_and_told_how_to_continue(tmp_path, monkeypatch, recorded, changes):
    path, state, calls = wire(tmp_path, monkeypatch, lambda request: pytest.fail("network"))
    ran_on_v2(path, state, recorded=recorded, **changes)
    monkeypatch.setattr(ntp, "measure_clock", lambda *a, **k: pytest.fail("clock read before the switch check"))
    before = (state / "execution-state.json").read_bytes()
    with pytest.raises(ExecutionBlocked, match="^broker_api changes from v2 to iolapi, refused: ") as caught:
        run(path, state)
    text = str(caught.value)
    assert "no broker_api key" in text and "Nothing was sent and the state is unchanged." in text
    assert '"broker_api": "v2" to continue on v2' in text and '"broker_api": "iolapi" to switch' in text
    assert (state / "execution-state.json").read_bytes() == before
    assert calls == [] and not (state / "clock.json").exists()


@pytest.mark.parametrize("recorded", [False, True])
def test_writing_v2_in_the_configuration_continues_a_v2_state_that_holds_a_position(tmp_path, monkeypatch, recorded):
    monkeypatch.setenv("IOL_USERNAME", "fictional-user")
    monkeypatch.setenv("IOL_PASSWORD", "fictional-pass")
    seen = []

    def respond(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(503, text="unavailable")
    path, state, _ = wire(tmp_path, monkeypatch, respond, broker_api="v2")
    ran_on_v2(path, state, recorded=recorded, **HELD)
    with pytest.raises(IOLAuthError):
        run(path, state)
    assert seen == [("POST", "/token")]  # past the switch check, to v2's own login
    assert "broker_api_changes" not in ledger(state)["strategy"]


def test_a_state_on_iolapi_runs_without_the_key(tmp_path, monkeypatch):
    order = recent_order()
    path, state, calls = wire(tmp_path, monkeypatch, proof_passes(order), orders=book(order))
    ran_on_v2(path, state)
    data = ledger(state)
    data["strategy"]["broker_api"] = "iolapi"
    ExecutionController._write(state / "execution-state.json", data)
    run(path, state)
    assert calls[-1] == "run_session" and "broker_api_changes" not in ledger(state)["strategy"]


# -- a whole state on the simulators: v2, then iolapi on a new day ------------------------

def start_v2(bot, now):
    day = now.astimezone(ART).date()
    bot.start_session(day, trading_day_before(day), clock_evidence={
        "session": day.isoformat(), "checked_at": now.isoformat(), "samples": 3, "offset_seconds": "0.1",
        "source": "synthetic_not_an_ntp_measurement"})


def test_a_state_runs_on_v2_then_switches_on_a_new_day_and_continues_on_iolapi(tmp_path):
    cfg = session_config(tmp_path)  # broker_api "iolapi"
    v2_cfg = dict(cfg, broker_api="v2")
    day1 = START  # the first entry window, as in test_iolapi_session
    day2 = datetime.combine(trading_day_after(day1.date()), day1.time(), tzinfo=ART)
    new_api = SyntheticNewAPI(day2, username=USER, password=PASSWORD)
    new_api.listing("AAA", 90)
    new_api.listing("CCC", 90, minimum=10)
    state = prepare(tmp_path, v2_cfg, new_api)  # one finished order, known to the account

    # Day 1, v2: the session is admitted and reads its history on v2's simulator.
    v2 = SyntheticAPI()
    v2.now = day1
    with ExecutionController(state, v2_cfg["account_id"], None) as controller:
        live.switch_broker_api(controller, v2_cfg, day1.date(), now=v2.now)
        budget = SessionBudget(controller, day1.date(), *session_limits(v2_cfg), now=v2.clock)
        with httpx.Client(transport=BudgetTransport(httpx.MockTransport(v2.handle), budget)) as http:
            bot = Candidate(controller, IOLMarket(NoReplayIOLClient(SyntheticAuth(), http), budget), v2_cfg,
                            clock=v2.clock, broker_api="v2")
            start_v2(bot, v2.now)
        assert bot.runtime["history_exclusions"] == {} and v2.requests > 0 and v2.writes == []
    v2_state = ledger(state)
    assert v2_state["strategy"]["broker_api"] == "v2"
    assert v2_state["strategy"]["config_hash"] == config_hash(v2_cfg)

    # Still day 1: the switch waits for a new day, and the candidate cannot skip it.
    with ExecutionController(state, cfg["account_id"], None) as controller:
        with pytest.raises(ExecutionBlocked, match="already started today"):
            live.switch_broker_api(controller, cfg, day1.date(), now=v2.now)
        with pytest.raises(ValueError, match="without a recorded switch"):
            Candidate(controller, None, cfg, clock=v2.clock, broker_api="iolapi")
    assert ledger(state) == v2_state

    # Day 2: no open order, no position, no budget yet. The switch is recorded first.
    with ExecutionController(state, cfg["account_id"], None) as controller:
        live.switch_broker_api(controller, cfg, new_api.today(), now=new_api.now)
    (change,) = ledger(state)["strategy"]["broker_api_changes"]
    assert change == {"from": "v2", "to": "iolapi", "at": day2.isoformat()}
    assert new_api.calls == []  # nothing was sent for the switch

    # Then the iolapi session, as run_live_iol builds it: proof, reconciliation, a buy.
    with session(cfg, state, new_api) as (controller, client, budget, readers):
        bot = Candidate(controller, live.market(cfg, client, budget), cfg, clock=new_api.clock, broker_api="iolapi")
        admit(bot, new_api)
        live.prove_account(cfg, controller.broker)
        assert controller.reconcile() is True and readers.proof is True
        bot.cycle()
        assert [i["code"] for i in bot.runtime["incidents"]] == []
        assert [(w[0], w[2]) for w in new_api.writes] == [("POST", "BUY")]
    final = ledger(state)
    assert final["strategy"]["broker_api"] == "iolapi" and final["strategy"]["config_hash"] == config_hash(v2_cfg)
    assert final["http_budget"]["day"] == day2.date().isoformat() and final["http_budget"]["total"] == 8000
    assert new_api.unexpected == [] and new_api.logins == ["password"]
