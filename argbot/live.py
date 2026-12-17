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
IOLAPI_EXPERIMENTAL = (
    "broker_api is 'iolapi': the adapter for IOL's new API is EXPERIMENTAL and v2 stays the default. "
    "The new API names no account number, so the session must prove the configured account with "
    "the state's own recent finished orders; a state without them stops (no_recent_orders) before "
    "any reconciliation or order.")
IOLAPI_PROOF_HELP = {
    "no_recent_orders": "the state holds no finished order with a broker number from the last {days} days, "
                        "so this session cannot be shown to be the configured account. This is a known "
                        "limit of the experimental iolapi adapter: run this state with broker_api v2",
    "order_not_found": "a recent order of the state was not found in this session's account",
    "order_mismatch": "a recent order of the state differs in this session's account",
    "read_failed": "the orders needed for the proof could not be read",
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
    """The session's one broker API: v2 (the default, also when absent) or iolapi."""
    from argbot.execution import ExecutionBlocked
    from argbot.strategy.candidate import BROKER_APIS

    api = cfg.get("broker_api", "v2")
    if not isinstance(api, str) or api not in BROKER_APIS:
        raise ExecutionBlocked("Unsupported broker API")
    return api


def _iolapi():
    """The new API's modules. A session that asked for iolapi never falls back to v2."""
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


def connect(cfg, http, user=None, password=None, *, book=None):
    """Client and broker of the configured API, both over the session's HTTP client.
    Sends no request.

    v2 reads IOL_USERNAME / IOL_PASSWORD itself when `user`/`password` are None. The new
    API names no account number: its readers carry the configured account_id only after
    `prove_account` has found the recent order numbers of `book` (the controller's
    orders) in this session's account."""
    if broker_api(cfg) == "iolapi":
        iolapi, iolapi_readers, _ = _iolapi()
        auth = iolapi.IOLApiAuth(user, password, http_client=http, refresh_margin=refresh_margin(cfg))
        client = iolapi.IOLApiClient(auth, http)
        readers = iolapi_readers.IOLApiReaders(account_id=cfg["account_id"], book=book or {})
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
    or order read; AccountNotProven (a fixed reason, never a number) otherwise. v2 reads
    its identity on every account read, so there is nothing to do."""
    if broker_api(cfg) != "iolapi":
        return
    _, iolapi_readers, _ = _iolapi()
    try:
        broker.prove_account()
    except iolapi_readers.AccountNotProven as exc:
        help_text = IOLAPI_PROOF_HELP.get(exc.reason, "")
        LOG.error("iolapi account proof refused (%s): %s. Nothing was sent.", exc.reason,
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


def run_live_iol(config_path: Path, state_dir: Path, *, environ=None, ask=input, interactive=None,
                 today: date | None = None) -> None:
    """One admitted session against IOL. Credentials come from IOL_USERNAME / IOL_PASSWORD.

    broker_api in the configuration picks one whole API for the session: v2 (the default,
    also when absent) or the experimental new API, iolapi. A session never mixes them and
    an iolapi session never falls back to v2: anything it needs that is missing stops it.
    """
    require_live_opt_in(environ=environ, ask=ask, interactive=interactive)
    import httpx

    from argbot.brokers.iol.budget import BudgetTransport, SessionBudget, session_limits
    from argbot.clock import ExchangeClock
    from argbot.execution import ExecutionBlocked, ExecutionController
    from argbot.ntp import measure_clock
    from argbot.paper_session import load_config
    from argbot.sessions import is_trading_day, trading_day_before
    from argbot.strategy.candidate import ART, Candidate, session_end, validate_config

    from argbot.logging_config import configure_live_logging

    configure_live_logging()
    silence_api_loggers()
    cfg = load_config(config_path)
    validate_config(cfg)
    api = broker_api(cfg)
    user = password = None
    if api == "iolapi":
        LOG.warning(IOLAPI_EXPERIMENTAL)
        _iolapi()
        user, password = iolapi_credentials(environ)
    day = today or datetime.now(timezone.utc).astimezone(ART).date()
    if not is_trading_day(day):
        raise ExecutionBlocked("Not a trading day in the reviewed calendar")
    previous = trading_day_before(day)
    state_dir = Path(state_dir)
    if not (state_dir / "execution-state.json").exists():
        ExecutionController.prepare(state_dir, cfg["account_id"], cash=cfg["assigned_capital"],
                                    external_positions=cfg.get("external_positions") or {},
                                    fee_reserve=cfg["fee_reserve"])
    raw_clock = measure_clock()
    offsets = raw_clock["offsets_seconds"]
    if len(offsets) != 3 or any(abs(x) > 10 for x in offsets):
        raise ExecutionBlocked("Initial clock rejected")
    evidence = dict(raw_clock, session=day.isoformat(), samples=3, offset_seconds=max(offsets, key=abs))
    (state_dir / "clock.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
    pc_clock = lambda: datetime.now(timezone.utc)  # noqa: E731
    exchange = ExchangeClock(pc_clock, timing.monotonic, measure=measure_clock)
    with ExecutionController(state_dir, cfg["account_id"], None) as controller, ExitStack() as stack:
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
        bot = Candidate(controller, market(cfg, client, budget), cfg, clock=pc_clock, exchange=exchange)
        bot.start_session(day, previous, clock_evidence=evidence)
        # The new API's readers carry the configured account_id itself, so comparing it
        # proves nothing. The session proves the account with the state's own recent
        # order numbers instead, after the admission (which needs fresh clock evidence)
        # and before the first reconciliation and any order.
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
