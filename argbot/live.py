"""Live trading with a real broker account. Off by default and gated twice.

1. The environment variable LIVE_TRADING must be exactly "true".
2. The operator must type the confirmation phrase at an interactive prompt.

Nothing here is financial advice. Live trading can lose money; you are solely
responsible for any use. Read README.md ("Going live") before considering it.
"""
from __future__ import annotations

from contextlib import ExitStack
from datetime import date, datetime, timezone
import json
import logging
import os
import sys
import time as timing
from pathlib import Path

LIVE_ENV = "LIVE_TRADING"
CONFIRMATION = "I UNDERSTAND THIS TRADES REAL MONEY"

LOG = logging.getLogger("argbot.live")
# Loggers that can print request lines, paths or bodies. httpx logs each request's full
# URL at INFO, query included, and a new-API order lookup carries its transaction_id
# there; httpcore logs connection details at DEBUG from child loggers (httpcore.http11).
API_LOGGERS = ("argbot.brokers.iol.auth", "argbot.brokers.iol.client", "argbot.brokers.iol.iolapi",
               "httpx", "httpcore")
# `disabled` covers one logger only and a later logging setup may clear it. The level
# also reaches child loggers without a level of their own, and stays if that happens.
API_LOG_LEVEL = logging.WARNING
# The bot reads at least once per cycle (poll_seconds) and a round can take a few
# minutes. The new API's token is renewed once less than poll_seconds plus this slack
# remains, so the renewal happens while the token is still valid.
REFRESH_SLACK_SECONDS = 180
# Kept until T+1 cash and the status of a partly filled order are confirmed live (see the
# open points in argbot/brokers/iol/iolapi_readers.py).
IOLAPI_KNOWN_LIMITS = (
    "This session uses IOL's new API (iolapi). Known limits: the cash available for T+1 buys and the "
    "status of a partly filled order are not confirmed against the real API yet. The account is proven "
    "with the state's own recent finished orders; a state without them needs one read-only v2 check at "
    "each start.")
IOLAPI_PROOF_HELP = {
    "no_recent_orders": "the state holds no finished order with a broker number from the last {days} days, "
                        "and no other identity check was available",
    "order_not_found": "a recent order of the state was not found in this session's account",
    "order_mismatch": "a recent order of the state differs in this session's account",
    "read_failed": "the orders needed for the proof could not be read",
    "v2_check_failed": "the state holds no finished order with a broker number from the last {days} days, "
                       "and the read-only v2 check of account_id could not be completed. The session needs "
                       "v2 to be reachable until the state has such an order",
    "v2_account_mismatch": "the state holds no finished order with a broker number from the last {days} days, "
                           "and v2 reports another account than account_id",
}


class LiveTradingDisabled(SystemExit):
    def __init__(self, message: str):
        super().__init__(message)


def require_live_opt_in(*, environ=None, ask=input, interactive=None) -> None:
    """Both gates or nothing. There is no flag that skips the typed confirmation."""
    environ = os.environ if environ is None else environ
    if environ.get(LIVE_ENV) != "true":
        raise LiveTradingDisabled(f"Live trading is disabled. Set {LIVE_ENV}=true to enable it "
                                  "(paper mode needs nothing).")
    interactive = sys.stdin.isatty() if interactive is None else interactive
    if not interactive:
        raise LiveTradingDisabled("Live trading needs an interactive terminal for the confirmation.")
    answer = ask(f'Type "{CONFIRMATION}" to continue: ')
    if answer.strip() != CONFIRMATION:
        raise LiveTradingDisabled("Confirmation did not match. Nothing was sent.")


def silence_api_loggers() -> None:
    """HTTP libraries and the IOL adapters must not print bodies, tokens or URLs.

    Fallback logins of the new API stay visible: they are warned on
    argbot.brokers.iol.auth_events, which is not one of these loggers."""
    for name in API_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(API_LOG_LEVEL)
        logger.disabled = True


def broker_api(cfg) -> str:
    """The session's one broker API: iolapi (the default, also when absent) or v2 (legacy)."""
    from argbot.brokers.iol.budget import DEFAULT_BROKER_API
    from argbot.execution import ExecutionBlocked
    from argbot.strategy.candidate import BROKER_APIS

    api = cfg.get("broker_api", DEFAULT_BROKER_API)
    if not isinstance(api, str) or api not in BROKER_APIS:
        raise ExecutionBlocked("Unsupported broker API")
    return api


def _iolapi():
    """The new API's modules. A session that asked for iolapi never trades through v2."""
    import importlib

    from argbot.execution import ExecutionBlocked

    try:
        return tuple(importlib.import_module(f"argbot.brokers.iol.{name}")
                     for name in ("iolapi", "iolapi_readers", "iolapi_market"))
    except ImportError as exc:
        raise ExecutionBlocked("broker_api 'iolapi' was requested but its adapter could not be loaded. "
                               "Nothing was sent.") from exc


def iolapi_credentials(environ=None) -> tuple[str, str]:
    """IOL_USERNAME / IOL_PASSWORD for the new API, which reads no environment itself."""
    from argbot.execution import ExecutionBlocked

    environ = os.environ if environ is None else environ
    user, password = environ.get("IOL_USERNAME"), environ.get("IOL_PASSWORD")
    if not user or not password:
        raise ExecutionBlocked("broker_api 'iolapi' needs IOL_USERNAME and IOL_PASSWORD. Nothing was sent.")
    return user, password


def refresh_margin(cfg) -> int:
    """Seconds before expiry at which the new API's token is renewed."""
    return cfg.get("poll_seconds", 300) + REFRESH_SLACK_SECONDS


def v2_identity(http, user, password) -> str:
    """The identity v2 reports for these credentials: a login and one estadocuenta read.

    The only use of v2 in an iolapi session. Its client stays inside this function, so
    neither the broker nor the market can reach it, and its tokens are kept in memory
    only. `http` is the session's client: its budget counts both requests."""
    from argbot.brokers.iol.adapter import NoReplayIOLClient
    from argbot.brokers.iol.auth import IOLAuth
    from argbot.brokers.iol.readers import account_identity

    LOG.info("No recent finished order in the state: checking account_id with one read-only v2 read.")
    client = NoReplayIOLClient(auth=IOLAuth(user, password, env="production", http_client=http), http_client=http)
    return account_identity(client.get_estado_cuenta())[0]


def connect(cfg, http, user=None, password=None, *, book=None):
    """Client and broker of the configured API, both over the session's HTTP client.
    Sends no request.

    v2 reads IOL_USERNAME / IOL_PASSWORD itself when `user`/`password` are None. The new
    API names no account number: its readers carry the configured account_id only after
    `prove_account` has found the recent order numbers of `book` (the controller's
    orders) in this session's account or, only for a book without any, after v2 has
    reported that same account_id (`v2_identity`)."""
    if broker_api(cfg) == "iolapi":
        iolapi, iolapi_readers, _ = _iolapi()
        auth = iolapi.IOLApiAuth(user, password, http_client=http, refresh_margin=refresh_margin(cfg))
        client = iolapi.IOLApiClient(auth, http)
        readers = iolapi_readers.IOLApiReaders(account_id=cfg["account_id"], book=book or {},
                                               identity_check=lambda: v2_identity(http, user, password))
        return client, iolapi.IOLApiExecutionBroker(client, read_order=readers.order,
                                                    read_account=readers.account,
                                                    prove_account=readers.prove)
    from argbot.brokers.iol.adapter import IOLExecutionBroker, NoReplayIOLClient
    from argbot.brokers.iol.auth import IOLAuth
    from argbot.brokers.iol.readers import IOLReaders

    auth = IOLAuth(user, password, env="production", http_client=http)
    client = NoReplayIOLClient(auth=auth, http_client=http)
    readers = IOLReaders(naive_order_timezone=cfg["broker_order_timezone"])
    return client, IOLExecutionBroker(client, read_order=readers.order, read_account=readers.account)


def prove_account(cfg, broker) -> None:
    """New API: the session proves it is the configured account before its first account
    or order read; AccountNotProven (a fixed reason, never a number) otherwise. Once
    proven, later calls in the session send nothing. v2 reads its identity on every
    account read, so there is nothing to do."""
    if broker_api(cfg) != "iolapi":
        return
    _, iolapi_readers, _ = _iolapi()
    try:
        broker.prove_account()
    except iolapi_readers.AccountNotProven as exc:
        help_text = IOLAPI_PROOF_HELP.get(exc.reason, "")
        LOG.error("iolapi account proof refused (%s): %s. No order was sent.", exc.reason,
                  help_text.format(days=iolapi_readers.PROOF_DAYS))
        raise


def market(cfg, client, budget):
    """The configured API's market input. On the new API the trade count comes from
    volume.shares only when the configuration opts in (count_trades_from_shares)."""
    if broker_api(cfg) == "iolapi":
        _, _, iolapi_market = _iolapi()
        return iolapi_market.IOLApiMarket(client, budget,
                                          count_trades_from_shares=cfg.get("count_trades_from_shares", False) is True)
    from argbot.brokers.iol.market import IOLMarket

    return IOLMarket(client, budget)


def switch_broker_api(controller, cfg, day: date, *, now=None) -> None:
    """Lets a state change broker_api only between sessions, with nothing at the broker.

    Runs before the clock check, the session budget and any request. A state without a
    recorded API ran on v2, whatever the configuration default is; a new state has none yet
    and nothing to switch. A configuration without the broker_api key never changes a
    state's API: the switch has to be written explicitly. A change is allowed only if every
    order of the state is finished, no session of this state started today (no budget
    recorded for `day`) and the bot holds no position. Otherwise it raises
    ExecutionBlocked naming the failed condition and writes nothing. An allowed change is
    recorded in the strategy state (broker_api, broker_api_changes) with one commit, whose
    audit event carries the change."""
    from argbot.execution import TERMINAL, ExecutionBlocked
    from argbot.strategy.candidate import config_hashes

    state = controller.state
    runtime = state.get("strategy")
    api = broker_api(cfg)
    if not runtime:
        return
    stored = runtime.get("broker_api", "v2")  # not DEFAULT_BROKER_API: only v2 ran unrecorded
    if stored == api:
        return
    refused = f"broker_api changes from {stored} to {api}, refused: "
    unchanged = " Nothing was sent and the state is unchanged."
    if "broker_api" not in cfg:
        # First, before the conditions below: a state that holds a position has to be told
        # how to keep running, because nothing watches its stops until it starts.
        raise ExecutionBlocked(refused + f"the configuration has no broker_api key, whose default is now {api}, "
                               f"and this state ran on {stored}. Write \"broker_api\": \"{stored}\" to continue on "
                               f"{stored}, or \"broker_api\": \"{api}\" to switch." + unchanged)
    if runtime.get("config_hash") not in config_hashes(cfg):
        raise ExecutionBlocked(refused + "other settings changed too; explicit migration required." + unchanged)
    unfinished = [o for o in state["orders"].values() if o["state"] not in TERMINAL]
    if unfinished:
        raise ExecutionBlocked(refused + f"{len(unfinished)} order(s) of the state are not finished. "
                               f"Let them finish on {stored} first." + unchanged)
    if (state.get("http_budget") or {}).get("day") == day.isoformat():
        raise ExecutionBlocked(refused + "a session of this state already started today. "
                               "Switch on a new trading day." + unchanged)
    if state["positions"]:
        raise ExecutionBlocked(refused + f"the bot holds {len(state['positions'])} position(s). "
                               f"Close them on {stored} first." + unchanged)
    change = {"from": stored, "to": api, "at": (now or datetime.now(timezone.utc)).isoformat()}
    runtime["broker_api"] = api
    runtime["broker_api_changes"] = list(runtime.get("broker_api_changes") or []) + [change]
    controller.strategy_checkpoint(runtime, {}, note={"broker_api_change": change})
    LOG.warning("broker_api changed from %s to %s on this state, between sessions, "
                "with no open order and no position.", stored, api)


def run_live_iol(config_path: Path, state_dir: Path, *, environ=None, ask=input, interactive=None,
                 today: date | None = None) -> None:
    """One admitted session against IOL. Credentials come from IOL_USERNAME / IOL_PASSWORD.

    broker_api in the configuration picks one whole API for the session: iolapi, IOL's new
    API (the default, also when absent), or v2, the legacy one. Market data, account reads and
    orders all use that API, and an iolapi session never falls back to v2: anything it needs
    that is missing stops it. Its one use of v2 is the read-only identity check of a state
    without recent finished orders.
    A state changes API only through switch_broker_api, checked before any request.
    """
    require_live_opt_in(environ=environ, ask=ask, interactive=interactive)
    import httpx

    from argbot.brokers.iol.budget import BudgetTransport, SessionBudget, session_limits
    from argbot.clock import ExchangeClock
    from argbot.execution import ExecutionBlocked, ExecutionController
    from argbot.ntp import measure_clock
    from argbot.paper_session import load_config
    from argbot.sessions import is_trading_day, require_reviewed, trading_day_before
    from argbot.strategy.candidate import ART, Candidate, config_warnings, session_end, validate_config

    from argbot.logging_config import configure_live_logging

    configure_live_logging()
    silence_api_loggers()
    cfg = load_config(config_path)
    validate_config(cfg)
    api = broker_api(cfg)
    user = password = None
    if api == "iolapi":
        LOG.warning(IOLAPI_KNOWN_LIMITS)
        _, iolapi_readers, _ = _iolapi()
        user, password = iolapi_credentials(environ)
    for warning in config_warnings(cfg):
        LOG.warning(warning)
    day = today or datetime.now(timezone.utc).astimezone(ART).date()
    # Before the state folder, the clock check and any login.
    try:
        require_reviewed(day)
    except ValueError as exc:
        raise ExecutionBlocked(str(exc)) from None
    if not is_trading_day(day):
        raise ExecutionBlocked("Not a trading day in the reviewed calendar")
    previous = trading_day_before(day)
    state_dir = Path(state_dir)
    if not (state_dir / "execution-state.json").exists():
        ExecutionController.prepare(state_dir, cfg["account_id"], cash=cfg["assigned_capital"],
                                    external_positions=cfg.get("external_positions") or {},
                                    fee_reserve=cfg["fee_reserve"])
    with ExecutionController(state_dir, cfg["account_id"], None) as controller, ExitStack() as stack:
        # A broker_api change is checked first: a refused one sends nothing, not even
        # the clock check, and writes nothing.
        switch_broker_api(controller, cfg, day)
        raw_clock = measure_clock()
        offsets = raw_clock["offsets_seconds"]
        if len(offsets) != 3 or any(abs(x) > 10 for x in offsets):
            raise ExecutionBlocked("Initial clock rejected")
        evidence = dict(raw_clock, session=day.isoformat(), samples=3, offset_seconds=max(offsets, key=abs))
        (state_dir / "clock.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        pc_clock = lambda: datetime.now(timezone.utc)  # noqa: E731
        exchange = ExchangeClock(pc_clock, timing.monotonic, measure=measure_clock)
        # The new API needs about twice the requests of v2 for the same work.
        budget = SessionBudget(controller, day, *session_limits(cfg))
        end = session_end(cfg)
        transport = BudgetTransport(httpx.HTTPTransport(retries=0), budget,
                                    before_send=lambda r: guard_request(r, controller, day, quote_now=exchange.now,
                                                                        end=end),
                                    quote_timeout_seconds=cfg.get("quote_timeout_seconds"))
        http = stack.enter_context(httpx.Client(transport=transport, timeout=25, follow_redirects=False))
        client, controller.broker = connect(cfg, http, user, password, book=controller.state["orders"])
        if api == "v2":
            account = controller.broker.account()
            if account.account_id != cfg["account_id"]:
                raise ExecutionBlocked("account_id in the configuration does not match the broker account")
        elif not iolapi_readers.has_proof_orders(controller.state["orders"], iolapi_readers.art_today()):
            # The state's orders cannot prove the account, so v2 must confirm account_id,
            # before the candidate exists as on v2. The result is never saved: every start
            # repeats this until the state has a recent finished order.
            prove_account(cfg, controller.broker)
        bot = Candidate(controller, market(cfg, client, budget), cfg, clock=pc_clock, exchange=exchange,
                        broker_api=api)
        bot.start_session(day, previous, clock_evidence=evidence)
        # The new API's readers carry the configured account_id itself, so comparing it
        # proves nothing. The session proves the account with the state's own recent
        # order numbers instead, after the admission (which needs fresh clock evidence)
        # and before the first reconciliation and any order. After the v2 check above,
        # this call sends nothing.
        prove_account(cfg, controller.broker)
        if not controller.reconcile() and not controller.exits_only:
            raise ExecutionBlocked("Startup reconciliation failed")
        bot.run_session(stop_requested=lambda: (state_dir / ".stop").exists())


def guard_request(request, controller, day, *, now=None, quote_now=None, end=None):
    """Last check before any order mutation leaves the process.

    Mutations only inside the admitted session, and a POST only while its quote is
    still within the age limit, judged on the same exchange clock as the quote.
    A login (v2 /token, new API /auth/token) is never an order mutation.
    """
    from datetime import time

    from argbot.brokers.iol.budget import LOGIN_PATHS
    from argbot.execution import QUOTE_EXPIRED, ExecutionBlocked, instant
    from argbot.strategy.candidate import ART

    if request.method in {"GET", "HEAD", "OPTIONS"} or request.url.path in LOGIN_PATHS:
        return
    current = (now or datetime.now(timezone.utc)).astimezone(ART)
    if current.date() != day or not time(10, 30) <= current.time() < (end or time(17)):
        raise ExecutionBlocked("Mutation outside admitted session")
    if request.method == "POST":
        orders = [o for o in controller.state["orders"].values() if o["state"] == "submitting"]
        quote_time = quote_now() if quote_now else current
        if (len(orders) != 1 or not orders[0].get("quote_expires_at")
                or quote_time > instant(orders[0]["quote_expires_at"])):
            raise ExecutionBlocked(QUOTE_EXPIRED)
