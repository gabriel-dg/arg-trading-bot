"""Strict readers for IOL's new API (experimental): the same AccountView / OrderView as
the v2 readers.

API behaviour they rest on:
- order numbers are shared with v2: an order placed through either API is found by
  its number, and the operations list filters by it (`transaction_id`);
- charges exist only in /broker/accounts/activities: the Buy/Sell row whose `id` is
  the order number carries commission, vat and other. They may post later than the
  execution;
- `completed` with fewer shares than requested is an order whose rest was cancelled,
  like v2's `terminada`;
- `cancelled` without executions has ticket_id "0" and an empty execution_date;
- operation times without an offset are Argentine times;
- `order_date` is the last change, not the submission, and no field gives the
  submission time. `submitted_at` carries order_date, which is never earlier than
  the submission, so "execution precedes order" is not checked.

Account identity. The new API names no account number: positions.account is the
account's country code. So the configured `account_id` (the v2 identity) stays the
lease key, and these readers carry it only after `prove_account` has found the book's
own recent order numbers in this session's account. Until then, and after a refusal,
every account and order view is refused. Only a book without recent finished orders
(`no_recent_orders`) may be shown to be the configured account another way: by the
identity an injected `identity_check` reads (`argbot live` reads it from v2). Without that
check it stays refused, and no other refusal ever reaches it. The outcome lives in the
readers' memory only, so each session proves the account again.

Open points (unknown shapes fail closed):
- which balance equals v2's hrs24.disponibleOperar during a session (`t1_cash` is a
  HYPOTHESIS);
- how IOL reports a partly executed order still in the book is unmeasured. It is
  expected as `pending` with executed.qty > 0 and read as open, with its executions
  and PROVISIONAL zero charges (`fees_provisional`), even if some charges are already
  posted: the final charges are booked once, when the order ends. Any other status is
  refused.

An order that ended (`completed`, `cancelled`) with executions still needs every charge
posted. Until then it is refused, and the controller sets it aside (exits only) until
a later read closes it. Each refused order logs a diagnosis without amounts, prices,
account or order numbers (`refusal_diagnosis`).
"""
from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import logging
import re
from typing import Callable
from zoneinfo import ZoneInfo

from argbot.brokers.iol.readers import operation_id
from argbot.execution import (TERMINAL, AccountView, ExecutionBlocked, OrderView, instant, integer, money,
                              parse_timestamp)

# Not argbot.brokers.iol.iolapi, which live silences: this one must stay visible.
LOG = logging.getLogger("argbot.brokers.iol.iolapi_readers")

ART = ZoneInfo("America/Argentina/Buenos_Aires")
SIDES = {"Compra": "BUY", "Venta": "SELL"}
CHARGE_TYPES = {"BUY": "Buy", "SELL": "Sell"}
TERMS = {"T0": "inmediata", "T1": "a24horas", "T2": "a48horas", "T3": "a72horas"}
BUCKETS = ("t0", "t1", "t2", "t3")
CASH_BASIS = "available.t0+t1"
NOT_POSTED = "charges_not_posted"
# Account proof: the book's most recent finished orders that IOL numbered, created
# within PROOF_DAYS (Argentine dates), at most PROOF_ORDERS of them, one list read
# each. At least PROOF_MIN_ORDERS must be checked and every checked one must match.
PROOF_ORDERS = 3
PROOF_MIN_ORDERS = 1
PROOF_DAYS = 30
# The v2 reasons come only from the identity check of a book without such orders.
PROOF_REASONS = frozenset({"no_recent_orders", "order_not_found", "order_mismatch", "read_failed",
                           "v2_check_failed", "v2_account_mismatch"})
# An order's charges are searched from its execution date (its booked date when
# nothing executed) up to this many days on: enough for T+3 settlement plus weekends
# and holidays, and bounded however old the order is.
CHARGE_DAYS = 10


def signed(value) -> Decimal:
    """A finite amount that may be negative (a buy's net, a settlement bucket)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("Invalid amount")
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("Invalid amount") from None
    if not result.is_finite():
        raise ValueError("Invalid amount")
    return result


class AccountNotProven(ExecutionBlocked):
    """The session was not shown to be the configured account. `reason` is one of
    PROOF_REASONS: no account or order number ever reaches the text."""

    def __init__(self, reason: str):
        if reason not in PROOF_REASONS:
            raise ValueError("Unknown account proof reason")
        self.reason = reason
        super().__init__("iolapi_account_unproven:" + reason)


def proof_orders(orders: dict, today: date, *, days: int = PROOF_DAYS,
                 limit: int = PROOF_ORDERS) -> list:
    """The book's most recent finished orders that IOL numbered, created within `days`."""
    start = today - timedelta(days=days)
    dated = []
    for order in orders.values():
        if order["state"] not in TERMINAL or not order["broker_id"]:
            continue
        created = instant(order["created_at"]).astimezone(ART)
        if start <= created.date() <= today:
            dated.append((created, order))
    dated.sort(key=lambda pair: pair[0], reverse=True)
    return [order for _, order in dated[:limit]]


def has_proof_orders(orders: dict, today: date) -> bool:
    """Whether the book can be proven with its own orders; if not, `no_recent_orders`."""
    return len(proof_orders(orders, today)) >= PROOF_MIN_ORDERS


def same_order(row: dict, order: dict) -> bool:
    """IOL's row is this book order: number, symbol, side, quantity and limit."""
    return (operation_id(row["order_id"]) == order["broker_id"]
            and row["symbol"] == order["symbol"]
            and SIDES.get(row["type"]) == order["side"]
            and integer(row["order"]["qty"], positive=True) == order["quantity"]
            and money(row["order"]["price"]) == money(order["limit"]))


def prove_account(client, orders: dict, today: date, *, days: int = PROOF_DAYS,
                  limit: int = PROOF_ORDERS) -> int:
    """Shows that `client`'s session is the account that placed the book's orders.

    Order numbers are shared with v2 and an operations list only shows the session's
    own account. Each checked order is looked up by its number from its Argentine
    creation date to today; the answer must be exactly that one order, as booked.
    Every request goes through the caller's client, so a session budget counts it.
    Returns how many orders matched.
    Raises AccountNotProven with a fixed reason; nothing read is kept or printed.
    """
    known = proof_orders(orders, today, days=days, limit=limit)
    if len(known) < PROOF_MIN_ORDERS:
        raise AccountNotProven("no_recent_orders")
    for order in known:
        start = instant(order["created_at"]).astimezone(ART).date()
        try:
            rows = client.operations(start, today, transaction_id=order["broker_id"],
                                     state="all", country="AR")
        except Exception:
            # IOL's error can quote its answer: only the fixed code leaves here.
            raise AccountNotProven("read_failed") from None
        if not isinstance(rows, list):
            raise AccountNotProven("read_failed")
        if not rows:
            raise AccountNotProven("order_not_found")
        try:
            # More than one row: the filter was ignored or the number is ambiguous.
            matched = len(rows) == 1 and same_order(rows[0], order)
        except Exception:
            raise AccountNotProven("read_failed") from None
        if not matched:
            raise AccountNotProven("order_mismatch")
    return len(known)


def _buckets(block: dict, name: str) -> dict:
    values = block[name]
    if not isinstance(values, dict) or any(k not in values for k in BUCKETS):
        raise ValueError(f"Incomplete {name} balances")
    return {k: signed(values[k]) for k in BUCKETS}


def t1_cash(balances: dict) -> Decimal:
    """HYPOTHESIS: cash to buy at T1 = available t0 + available t1.

    The settlement buckets do not accumulate as v2's per-settlement disponibleOperar
    does, so this sum stands in for v2's hrs24.disponibleOperar. It has not been
    shown equal to it during a session; the cash check limits buys on any shortfall.
    """
    ars = balances["ars"]
    if not isinstance(ars, dict) or ars.get("currency") != "ARS":
        raise ValueError("Missing ARS balances")
    available = _buckets(ars, "available")
    _buckets(ars, "totals")
    _buckets(ars, "committed")
    return available["t0"] + available["t1"]


def holdings(positions: dict) -> dict[str, int]:
    rows = positions["positions"]
    if not isinstance(rows, list):
        raise ValueError("Incomplete position list")
    count = positions.get("positions_count")
    if count is not None and (isinstance(count, bool) or count != len(rows)):
        raise ValueError("Position count disagrees with rows")
    result: dict[str, int] = {}
    for row in rows:
        symbol = row["instrument"]["symbol"]
        if not isinstance(symbol, str) or not symbol:
            raise ValueError("Missing holding identity")
        result[symbol] = result.get(symbol, 0) + integer(row["quantity"])
    return result


def open_order_ids(rows: list) -> frozenset:
    if not isinstance(rows, list):
        raise ValueError("Incomplete active order list")
    ids = []
    for row in rows:
        # Read with state=pending: anything else in the answer must be reviewed.
        if row["status"] != "pending":
            raise ValueError("Unknown order state")
        ids.append(operation_id(row["order_id"]))
    if len(ids) != len(set(ids)):
        raise ValueError("Duplicate active order identifier")
    return frozenset(ids)


def normalize_account(balances: dict, positions: dict, pending: list, identity: str) -> AccountView:
    """`identity` is the proven configured identity; positions.account names no account."""
    return AccountView(str(t1_cash(balances)), holdings(positions), open_order_ids(pending),
                       identity, CASH_BASIS)


def operation_time(value) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError("Missing operation time")
    parsed = parse_timestamp(value)
    # Times without an offset are Argentine (UTC-3). An explicit offset is kept as given.
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=ART)


def charges(activities: list, broker_id: str, side: str, filled: int, gross: Decimal) -> Decimal:
    """Charges from the activity rows of this order; absent is never zero.

    The rows must cover every executed share and reconcile to the cent: for a buy
    -net = gross + charges, for a sale net = gross - charges (checked on the sum).
    """
    if not isinstance(activities, list):
        raise ValueError("Incomplete activity list")
    rows = [a for a in activities if isinstance(a, dict) and str(a.get("id")) == broker_id]
    if filled == 0:
        if rows:
            raise ValueError("Charges without executions")
        return Decimal(0)
    if not rows:
        raise ValueError(NOT_POSTED)
    count, fees, net = 0, Decimal(0), Decimal(0)
    for row in rows:
        if row["activity_type"] != CHARGE_TYPES[side]:
            raise ValueError("Charge activity type mismatch")
        if row["currency"] != "ARS":
            raise ValueError("Unsupported charge currency")
        if row["status"] != "completed":
            raise ValueError(NOT_POSTED)
        parts = row["fees"]
        fees += money(parts["commission"]) + money(parts["vat"]) + money(parts["other"])
        count += integer(row["qty"], positive=True)
        net += signed(row["net_amount"])
    if count < filled:
        raise ValueError(NOT_POSTED)
    if count > filled:
        raise ValueError("Charge activities exceed executions")
    if fees < 0 or (-net if side == "BUY" else net) != (gross + fees if side == "BUY" else gross - fees):
        raise ValueError("Charge activity does not reconcile")
    return fees


def normalize_order(row: dict, activities: list, account_id: str) -> OrderView:
    broker_id = operation_id(row["order_id"])
    if row["currency"] != "ARS":
        raise ValueError("Order currency mismatch")
    if row["term"] not in TERMS:
        raise ValueError("Order settlement not recognised")
    if row["type"] not in SIDES:
        raise ValueError("Order side not recognised")
    side = SIDES[row["type"]]
    requested = integer(row["order"]["qty"], positive=True)
    limit = money(row["order"]["price"])
    if limit <= 0:
        raise ValueError("Order type mismatch")  # a market order carries no limit
    filled = integer(row["executed"]["qty"])
    gross = money(row["executed"]["amount"])
    if filled > requested:
        raise ValueError("Execution details do not reconcile with order")
    if (filled == 0) != (gross == 0) or gross < 0:
        raise ValueError("Executed gross disagrees with executed quantity")
    raw = row["status"]
    if raw == "pending":
        status = "open"
    elif raw == "cancelled":
        status = "cancelled"
    elif raw == "rejected":
        if filled:
            raise ValueError("Rejected order has executions")
        status = "rejected"
    elif raw == "completed":
        if filled == 0:
            raise ValueError("Completed order without executions")
        status = "filled" if filled == requested else "cancelled"
    else:
        raise ValueError("Unsupported order state")
    if filled:
        operation_time(row["execution_date"])
    elif row["execution_date"] not in ("", None):
        raise ValueError("Execution time without executions")
    # Charges of an open order may be missing or cover only some of its executions. They
    # are not read until it ends: a charge that moved on an open order is a correction.
    provisional = status == "open" and filled > 0
    fees = Decimal(0) if provisional else charges(activities, broker_id, side, filled, gross)
    submitted = operation_time(row["order_date"])
    return OrderView(broker_id, row["symbol"], side, requested, str(limit), submitted.isoformat(),
                     status, filled, str(gross), str(fees), account_id,
                     "explicit_ART_convention", row["order_date"], TERMS[row["term"]],
                     fees_provisional=provisional)


def _status_word(value) -> str:
    """A status IOL sent, only if it looks like one: other text could carry data."""
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z_]{1,32}", value) else "unrecognized"


def _count_text(block) -> str:
    try:
        return str(integer(block["qty"]))
    except (ValueError, KeyError, TypeError):
        return "invalid"


def refusal_diagnosis(row, activities) -> str:
    """Why an order may have been refused: its raw status, its executed and requested
    quantities, and how many activity rows it has and their statuses. Never an amount,
    a price, or an account or order number. It accepts any shape and never raises."""
    row = row if isinstance(row, dict) else {}
    number = row.get("order_id")
    rows = [a for a in activities if isinstance(a, dict) and number is not None
            and str(a.get("id")) == str(number)] if isinstance(activities, list) else []
    statuses = ",".join(sorted({_status_word(a.get("status")) for a in rows})) or "none"
    return (f"status={_status_word(row.get('status'))} executed={_count_text(row.get('executed'))} "
            f"requested={_count_text(row.get('order'))} activity_rows={len(rows)} activity_statuses={statuses}")


def art_today() -> date:
    return datetime.now(ART).date()


class IOLApiReaders:
    """Reader callbacks for IOLApiExecutionBroker.

    `account_id` is the configured identity and `book` the controller's orders when
    the session connected. Views carry that identity only after `prove` has passed,
    once per reader (one client session). A refusal is kept: later calls raise it
    again without spending requests.
    `identity_check` returns the account identity read some other way. It is called at
    most once, only when the book's orders fail with `no_recent_orders`, and must return
    `account_id` exactly; an error or another identity is a refusal.
    The account endpoints are read on every reconciliation. An order read does not
    read positions: they name no account, the proof stands for the session.
    Lists need dates: open orders are looked up `open_order_days` back and an order
    `order_days` back (the bot's orders are day orders). An order the book holds is
    looked up from its own booked date when that is older, so a reconciliation that
    re-reads old orders of the book still finds them; its charges are read from its
    execution date, at most CHARGE_DAYS on. Not found is a refusal, never an absent
    order.
    """

    def __init__(self, *, account_id: str, book: dict, today: Callable[[], date] = art_today,
                 order_days: int = 10, open_order_days: int = 7, proof_days: int = PROOF_DAYS,
                 proof_orders: int = PROOF_ORDERS, identity_check: Callable[[], str] | None = None):
        if not isinstance(account_id, str) or not account_id.strip():
            raise ValueError("Account identity required")
        if not isinstance(book, dict):
            raise TypeError("The book's orders are required")
        if order_days < 1 or open_order_days < 1 or proof_days < 1 or proof_orders < PROOF_MIN_ORDERS:
            raise ValueError("Lookback windows must be positive")
        if identity_check is not None and not callable(identity_check):
            raise TypeError("The identity check must be callable")
        self.account_id = account_id
        self.book = deepcopy(book)
        # Booked date (Argentina) of each order IOL numbered.
        self._booked = {o["broker_id"]: instant(o["created_at"]).astimezone(ART).date()
                        for o in self.book.values() if o.get("broker_id")}
        self.today = today
        self.order_days, self.open_order_days = order_days, open_order_days
        self.proof_days, self.proof_orders = proof_days, proof_orders
        self.identity_check = identity_check
        self.proof = None  # None: not tried yet; True: proven; otherwise the refusal reason

    def prove(self, client) -> str:
        """The configured identity once this session has proven it; AccountNotProven otherwise."""
        if self.proof is None:
            try:
                try:
                    prove_account(client, self.book, self.today(), days=self.proof_days,
                                  limit=self.proof_orders)
                except AccountNotProven as exc:
                    if exc.reason != "no_recent_orders" or self.identity_check is None:
                        raise
                    self._check_identity()
            except AccountNotProven as exc:
                self.proof = exc.reason
                raise
            self.proof = True
        if self.proof is not True:
            raise AccountNotProven(self.proof)
        return self.account_id

    def _check_identity(self) -> None:
        try:
            matched = self.identity_check() == self.account_id
        except Exception as exc:
            # The error can quote an answer or a URL: only its class name is logged.
            LOG.warning("Account identity check failed: %s", type(exc).__name__)
            raise AccountNotProven("v2_check_failed") from None
        if not matched:
            raise AccountNotProven("v2_account_mismatch")

    def account(self, client) -> AccountView:
        identity = self.prove(client)
        balances = client.balances("AR")
        positions = client.positions("AR")
        today = self.today()
        pending = client.operations(today - timedelta(days=self.open_order_days), today,
                                    state="pending", country="AR")
        return normalize_account(balances, positions, pending, identity)

    def order(self, client, broker_id: str) -> OrderView:
        identity = self.prove(client)
        today = self.today()
        start = today - timedelta(days=self.order_days)
        booked = self._booked.get(str(broker_id))
        if booked is not None and booked < start:
            start = booked
        # The spec gives no default state for this list: ask for all of them.
        rows = client.operations(start, today, transaction_id=str(broker_id), state="all",
                                 country="AR")
        if len(rows) != 1:
            raise ValueError("Order not found" if not rows else "More than one order for one number")
        executed = rows[0].get("execution_date") if isinstance(rows[0], dict) else None
        anchor = operation_time(executed).astimezone(ART).date() if executed else start
        last = max(start, min(today, anchor + timedelta(days=CHARGE_DAYS)))
        activities = client.activities(start, last, country="AR")
        try:
            detail = normalize_order(rows[0], activities, identity)
        except (ValueError, KeyError, TypeError):
            LOG.warning("Order refused: %s", refusal_diagnosis(rows[0], activities))
            raise
        if detail.broker_id != broker_id:
            raise ValueError("Broker returned another order")
        return detail
