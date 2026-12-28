"""argbot/sessions.py: the reviewed calendar, and every entry point refusing a day outside it.

Offline: a stub candidate for the live wiring, synthetic clocks and accounts.
"""
from datetime import date, datetime, timedelta

import pytest

from test_agent_monitor import clock_at, enabled, recording, write_config  # noqa: F401
from test_iolapi_live import ENV, restore_loggers, wire  # noqa: F401
from test_operational_candidate import Broker, Clock, Market, config
from argbot import live, ntp
from argbot.agents import advisor_runner, monitor
from argbot.execution import ExecutionBlocked, ExecutionController
from argbot.paper_session import run_paper_session
from argbot.sessions import (REVIEWED_FROM, REVIEWED_THROUGH, is_reviewed, is_trading_day, require_reviewed,
                             trading_day_after, trading_day_before, trading_days_between)
from argbot.strategy.candidate import ART, Candidate

PAPER_CONFIG = "configs/examples/strategy.example.json"
LAST = date(2027, 11, 18)       # a Thursday
UNREVIEWED = date(2027, 11, 19)  # a Friday: a weekday that no list closes


# -- the calendar --------------------------------------------------------------------------

@pytest.mark.parametrize("day,open_", [
    (date(2026, 12, 7), True),    # non-working day for tourism: BYMA traded
    (date(2026, 12, 30), True),
    (date(2026, 12, 31), False),
    (date(2027, 1, 1), False),
    (date(2027, 1, 4), True),
    (date(2027, 2, 8), False),
    (date(2027, 2, 9), False),
    (date(2027, 3, 24), False),
    (date(2027, 3, 25), True),    # Jueves Santo
    (date(2027, 3, 26), False),
    (LAST, True),
])
def test_open_and_closed_days(day, open_):
    assert is_reviewed(day) and is_trading_day(day) is open_


def test_the_new_year_gap_joins_30_december_and_4_january():
    assert trading_day_after(date(2026, 12, 30)) == date(2027, 1, 4)
    assert trading_day_before(date(2027, 1, 4)) == date(2026, 12, 30)
    assert trading_days_between(date(2026, 12, 30), date(2027, 1, 4)) == 1


def test_the_reviewed_range_is_explicit_and_fails_closed_outside_it():
    assert (REVIEWED_FROM, REVIEWED_THROUGH) == (date(2026, 1, 1), LAST)
    require_reviewed(REVIEWED_FROM)
    require_reviewed(LAST)
    # 8 December 2027 is a listed closure: listing a date does not approve its year.
    for day in (date(2025, 12, 31), UNREVIEWED, date(2027, 12, 8), date(2028, 1, 3)):
        assert not is_reviewed(day)
        with pytest.raises(ValueError, match="outside the reviewed calendar .*2027-11-18"):
            require_reviewed(day)


# -- entry points --------------------------------------------------------------------------

@pytest.mark.parametrize("api", ["v2", "iolapi"])
@pytest.mark.parametrize("day,reason", [
    (UNREVIEWED, "outside the reviewed calendar"),
    (date(2026, 12, 31), "Not a trading day"),
])
def test_live_refuses_before_the_state_the_clock_and_any_login(tmp_path, monkeypatch, api, day, reason):
    path, _, calls = wire(tmp_path, monkeypatch, lambda request: pytest.fail("network"), broker_api=api)
    monkeypatch.setattr(ntp, "measure_clock", lambda *a, **k: pytest.fail("clock read before the calendar check"))
    new_state = tmp_path / "new-state"
    with pytest.raises(ExecutionBlocked, match=reason):
        live.run_live_iol(path, new_state, environ=dict(ENV), ask=lambda prompt: live.CONFIRMATION,
                          interactive=True, today=day)
    assert calls == [] and not new_state.exists()


@pytest.mark.parametrize("day,admitted", [(date(2027, 1, 4), True), (LAST, True), (UNREVIEWED, False)])
def test_the_candidate_admits_only_reviewed_days(tmp_path, day, admitted):
    cfg, clock = config(str(tmp_path)), Clock()
    clock.now = datetime(day.year, day.month, day.day, 11, 20, tzinfo=ART)
    folder = tmp_path / "candidate"
    ExecutionController.prepare(folder, cfg["account_id"], cash=cfg["assigned_capital"], fee_reserve=cfg["fee_reserve"])
    evidence = {"session": day.isoformat(), "checked_at": clock().isoformat(), "samples": 3,
                "offset_seconds": "0.1", "source": "synthetic"}
    with ExecutionController(folder, cfg["account_id"], Broker(cfg)) as controller:
        bot = Candidate(controller, Market(clock), cfg, clock=clock)
        if admitted:
            bot.start_session(day, trading_day_before(day), clock_evidence=evidence)
            assert bot.runtime["day"] == day.isoformat()
        else:
            with pytest.raises(ValueError, match="Session calendar mismatch"):
                bot.start_session(day, trading_day_before(day), clock_evidence=evidence)


def test_the_monitor_refuses_an_unreviewed_day_loudly(tmp_path, recording, monkeypatch, enabled):  # noqa: F811
    path, cfg, _ = recording
    clock_at(monkeypatch, [datetime(2027, 11, 19, 11, tzinfo=ART)])
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="outside the reviewed calendar"):
        monitor.watch(path.parent, write_config(tmp_path, cfg), enabled, out=out)
    assert not out.exists()


def test_the_advisor_refuses_an_unreviewed_day_before_reading_the_authorization(tmp_path, monkeypatch):
    monkeypatch.setattr(advisor_runner, "policy", lambda path: {})
    monkeypatch.setattr(advisor_runner.observer, "bind", lambda *a: ({}, tmp_path))
    monkeypatch.setattr(advisor_runner, "authorization", lambda *a: pytest.fail("authorization read"))
    with pytest.raises(ValueError, match="outside the reviewed calendar"):
        advisor_runner.watch(tmp_path, "config", "policy", "authorization", out=tmp_path / "out",
                             clock=lambda: datetime(2027, 11, 19, 11, tzinfo=ART),
                             sleep=lambda _: pytest.fail("no observation expected"))
    assert not (tmp_path / "out").exists()


def test_paper_crosses_the_new_year_gap(tmp_path):
    report = run_paper_session(PAPER_CONFIG, tmp_path / "run", session=date(2026, 12, 30), days=2)
    assert report["sessions"] == ["2026-12-30", "2027-01-04"]
    assert report["book_matches_paper_broker"] and report["incidents"] == 0


@pytest.mark.parametrize("session,days", [
    (UNREVIEWED, 1),
    (LAST, 2),                          # starts inside the range and leaves it
    (LAST - timedelta(days=1), 3),
    (date(2025, 12, 30), 1),
])
def test_paper_refuses_a_run_outside_the_range_before_writing(tmp_path, session, days):
    out = tmp_path / "run"
    with pytest.raises(ValueError, match="outside the reviewed calendar"):
        run_paper_session(PAPER_CONFIG, out, session=session, days=days)
    assert not out.exists()
