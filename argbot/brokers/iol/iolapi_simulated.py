"""Offline fake of IOL's new API, for the experimental iolapi adapter and httpx.MockTransport.

`SyntheticNewAPI.handle` answers the endpoints the adapter reads and writes, in the
shapes it expects: the login (/auth/token), asset data, quote, depth and daily bars,
balances, positions, the operations and activities lists, order placement and
cancellation. Every symbol, price, amount and order number it holds is invented. It
opens no socket, reads no environment, writes no file and is not wired to any command:
it exists for offline tests and demos only.

What it imitates on purpose, because the adapter must cope with it:
- the {meta, data, error} envelope, with meta.total_count on lists;
- a bearer token on every request but the login, and 401 without one;
- order numbers looked up by `transaction_id` inside a start_date/end_date window,
  matched on the order's booked date in Argentina;
- order and execution times without an offset (Argentine times), and `order_date` as
  the order's last change, not its submission;
- charges only in the activities list, and possibly later than the execution
  (`fill(number, post_charges=False)`, then `post_charges(number)`);
- a partly executed order that stays `pending` without posted charges
  (`fill(number, quantity=4)`), then completes with another `fill` or is cancelled with
  its executions kept. IOL's own answer for such an order has not been measured;
- a repeated X-Idempotency-Key answered 409, so a replayed order is visible;
- `trading_info.minimum_quantity` per instrument (`listing(..., minimum=10)`), which the
  adapter's quote validator refuses unless it is 1.
It does not imitate business rejections other than selling more than is held, rate
limits, or anything else IOL may do. Fills happen only when a caller asks.
"""
from __future__ import annotations

import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from argbot.brokers.iol.iolapi import BASE_URL, TOKEN_PATH
from argbot.sessions import trading_day_before

ART = ZoneInfo("America/Argentina/Buenos_Aires")
HOST = httpx.URL(BASE_URL).host
ASSETS = "/broker/assets/"
MARKET_DATA = "/broker/market-data/"
BALANCES = "/broker/accounts/AR/balances"
POSITIONS = "/broker/accounts/AR/positions"
OPS = "/broker/accounts/activities/operations"
ACTIVITIES = "/broker/accounts/activities"
ORDERS = "/broker/orders"
ORDER_FIELDS = frozenset({"symbol", "market_id", "side", "order_type", "quantity", "limit_price",
                          "due_date", "settlement_term"})
CENT = Decimal("0.01")
TICK = Decimal("0.10")  # the book is one tick each side of the last price
BOOK_SIZE = 10000
# Invented charges, together under the 1% fee reservation of the example configuration.
COMMISSION = Decimal("0.006")
VAT = Decimal("0.21")  # on the commission
MARKET_FEE = Decimal("0.0008")
# Cash a pending buy holds: its amount plus 1%, like the book's own reservation.
BUY_HOLD = Decimal("1.01")
# Daily bars: HISTORY_DAYS calendar days ending the trading day before today, flat at
# 99 and then one lower day, so the example rules see a pullback.
HISTORY_DAYS = 41
FLAT_BAR = {"open": 99, "high": 100, "low": 98, "close": 99, "volume": 1000}
LAST_BAR = {"open": 92, "high": 92, "low": 90, "close": 91, "volume": 1000}


def _fees(gross: Decimal) -> tuple:
    """(commission, vat, market fee) of an executed amount."""
    commission = (gross * COMMISSION).quantize(CENT)
    return commission, (commission * VAT).quantize(CENT), (gross * MARKET_FEE).quantize(CENT)


def _naive(moment: datetime) -> str:
    """Argentine wall time without an offset, as the order and activity rows carry it."""
    return moment.astimezone(ART).replace(tzinfo=None).isoformat()


def _envelope(data, status: int = 200, **meta) -> httpx.Response:
    return httpx.Response(status, json={"meta": {"status_code": status, **meta}, "data": data, "error": None})


def _listing(rows: list) -> httpx.Response:
    return _envelope(rows, total_count=len(rows))


def _error(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"meta": {"status_code": status}, "data": None,
                                        "error": {"message": message, "code": code, "details": None}})


def _window(params):
    try:
        start, end = date.fromisoformat(params["start_date"]), date.fromisoformat(params["end_date"])
    except (KeyError, ValueError):
        return None
    return (start, end) if start <= end else None


class SyntheticNewAPI:
    """An invented account on a fake of IOL's new API. Use `handle` as the MockTransport
    handler and `clock` / `today` as the session's clock; move `now` to move time.

    `cash` is the account's ARS cash. A pending buy holds BUY_HOLD of its amount; a fill
    moves the cash by the executed amount and its charges at once, whether or not the
    charges have been posted to the activities list yet.
    """

    def __init__(self, now: datetime, *, cash="100000", username="synthetic-user",
                 password="synthetic-pass", first_order: int = 770101):
        if now.tzinfo is None:
            raise ValueError("The simulator's clock needs a timezone")
        self.now = now
        self.cash = Decimal(str(cash))
        self.username, self.password = username, password
        self.instruments: dict[str, dict] = {}
        self.orders: dict[str, dict] = {}  # by order number, in placement order
        self.positions: dict[str, int] = {}
        self.activities: list[dict] = []
        # What the tests look at: every request, the accepted writes, the order numbers
        # looked up, the grants made and anything the fake does not serve.
        self.requests = 0
        self.calls: list[tuple[str, str]] = []
        self.writes: list[tuple[str, str, str]] = []  # (method, order number, side)
        self.lookups: list[str] = []
        self.logins: list[str] = []
        self.keys: dict[str, str | None] = {}  # idempotency key -> order number
        self.unexpected: list[tuple[str, str]] = []
        self._bearers: set[str] = set()
        self._refresh: set[str] = set()
        self._next = first_order
        self._tickets = 0

    # -- clock and set-up -------------------------------------------------------
    def clock(self) -> datetime:
        return self.now

    def today(self) -> date:
        return self.now.astimezone(ART).date()

    def listing(self, symbol: str, price, *, minimum: int = 1, low=89, high=100) -> None:
        """An instrument at `price`; the day's range is [low, high], widened to the price."""
        self.instruments[symbol] = {"price": Decimal(str(price)), "minimum": minimum,
                                    "low": Decimal(str(low)), "high": Decimal(str(high))}

    def set_price(self, symbol: str, price) -> None:
        self.instruments[symbol]["price"] = Decimal(str(price))

    def seed_finished_order(self, number: str, symbol: str, side: str, quantity: int, limit,
                            created_at: datetime) -> None:
        """An order of the account that ended before the session, cancelled with nothing
        executed: what a book's earlier order looks like when it is looked up."""
        if number in self.orders:
            raise ValueError("Order number already used")
        self.orders[number] = self._order(number, symbol, side, quantity, Decimal(str(limit)), created_at)
        self.orders[number]["status"] = "cancelled"

    # -- what the market does -----------------------------------------------------
    def fill(self, number: str, quantity: int | None = None, *, post_charges: bool = True) -> None:
        """Executes a pending order at its limit, now: `quantity` more shares, or all that is left.

        While shares remain the order stays `pending` and its charges are not posted. The
        charges are those of the whole executed amount, so an order filled in parts moves
        the same cash as one filled at once."""
        order = self.orders[number]
        if order["status"] != "pending":
            raise ValueError("Only a pending order can fill")
        left = order["quantity"] - order["filled"]
        quantity = left if quantity is None else quantity
        if type(quantity) is not int or not 0 < quantity <= left:
            raise ValueError("Invalid fill quantity")
        gross = quantity * order["limit"]
        fees = _fees(order["gross"] + gross)
        charged = sum(fees) - sum(order["fees"] or ())
        self._tickets += 1
        order.update(status="completed" if quantity == left else "pending", filled=order["filled"] + quantity,
                     gross=order["gross"] + gross, fees=fees,
                     executed_at=self.now, changed=self.now, ticket=str(self._tickets))
        sign = 1 if order["side"] == "BUY" else -1
        self.positions[order["symbol"]] = self.positions.get(order["symbol"], 0) + sign * quantity
        self.cash += -sign * gross - charged
        if post_charges and order["status"] != "pending":
            self.post_charges(number)

    def post_charges(self, number: str) -> None:
        """Posts the charge activity of an order that ended with executions (once)."""
        order = self.orders[number]
        if order["status"] == "pending" or not order["filled"] or order["charges_posted"]:
            raise ValueError("Nothing to post")
        total = sum(order["fees"])
        net = -(order["gross"] + total) if order["side"] == "BUY" else order["gross"] - total
        commission, vat, other = order["fees"]
        self.activities.append({
            "id": number, "ticket_id": order["ticket"],
            "activity_type": "Buy" if order["side"] == "BUY" else "Sell", "account_type": "CI AR$",
            "trade_date": _naive(order["executed_at"]),
            "settlement_date": _naive(order["executed_at"] + timedelta(days=1)),
            "qty": order["filled"], "price": float(order["limit"]), "currency": "ARS",
            "net_amount": float(net),
            "fees": {"commission": float(commission), "vat": float(vat), "other": float(other)},
            "status": "completed"})
        order["charges_posted"] = True

    # -- transport ----------------------------------------------------------------
    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        method, path = request.method, request.url.path
        self.calls.append((method, path))
        if request.url.host != HOST:
            return self._unexpected(request)
        if path == TOKEN_PATH:
            return self._login(request) if method == "POST" else self._unexpected(request)
        if request.headers.get("Authorization") not in self._bearers:
            return _error(401, "UNAUTHORIZED", "Missing or unknown access token")
        params = request.url.params
        if method == "GET":
            if path.startswith(ASSETS):
                return self._asset(path[len(ASSETS):], params, request)
            if path.startswith(MARKET_DATA):
                parts = path[len(MARKET_DATA):].split("/")
                if len(parts) == 2:
                    return self._market(parts[0], parts[1], params, request)
            if path == BALANCES:
                return _envelope(self._balances())
            if path == POSITIONS:
                return _envelope(self._positions())
            if path == OPS:
                return self._operations(params, request)
            if path == ACTIVITIES:
                return self._activities(params, request)
        elif method == "POST" and path == ORDERS:
            return self._place(request)
        elif method == "DELETE" and path.startswith(ORDERS + "/"):
            return self._cancel(path[len(ORDERS) + 1:])
        return self._unexpected(request)

    def _unexpected(self, request):
        self.unexpected.append((request.method, request.url.path))
        return _error(404, "NOT_FOUND", "Not served by the simulator")

    def _login(self, request):
        try:
            body = json.loads(request.content)
        except ValueError:
            body = None
        grant = body.get("grant_type") if isinstance(body, dict) else None
        if grant == "password":
            accepted = body.get("username") == self.username and body.get("password") == self.password
        elif grant == "refresh_token":
            accepted = body.get("refresh_token") in self._refresh
        else:
            accepted = False
        if not accepted:
            return _error(401, "INVALID_GRANT", "Login refused")
        self.logins.append(grant)
        access, refresh = f"synthetic-access-{len(self.logins)}", f"synthetic-refresh-{len(self.logins)}"
        self._bearers.add("Bearer " + access)
        self._refresh.add(refresh)
        return _envelope({"access_token": access, "refresh_token": refresh, "expires_in": 1200,
                          "token_type": "bearer"})

    # -- market data --------------------------------------------------------------
    def _asset(self, symbol, params, request):
        item = self.instruments.get(symbol)
        if item is None or params.get("market") != "BCBA":
            return self._unexpected(request)
        return _envelope({"symbol": symbol, "market": "BCBA",
                          "trading_info": {"lot_size": 1, "minimum_quantity": item["minimum"],
                                           "minimum_investment": 0}})

    def _market(self, symbol, kind, params, request):
        item = self.instruments.get(symbol)
        if item is None or params.get("market") != "BCBA":
            return self._unexpected(request)
        if kind == "bars":
            return self._bars(symbol, params)
        if kind not in ("quote", "depth") or params.get("term") != "T1":
            return self._unexpected(request)
        price, stamp = item["price"], self.now.astimezone(ART).isoformat()
        if kind == "depth":
            return _envelope({"symbol": symbol, "market": "BCBA", "settlement_term": "T1", "lot_size": 1,
                              "last_updated": stamp,
                              "bids": [{"price": float(price - TICK), "size": BOOK_SIZE, "position": 1}],
                              "asks": [{"price": float(price + TICK), "size": BOOK_SIZE, "position": 1}]})
        local = self.now.astimezone(ART)
        minutes = local.hour * 60 + local.minute  # the day's counters only grow
        previous = Decimal(LAST_BAR["close"])
        return _envelope({
            "symbol": symbol, "market": "BCBA", "settlement_term": "T1", "currency": "ARS",
            "prices": {"current": float(price), "open": float(previous), "close": float(price),
                       "high": float(max(price, item["high"])), "low": float(min(price, item["low"])),
                       "previous_close": float(previous)},
            "change": {"amount": float(price - previous),
                       "percent": float(((price / previous - 1) * 100).quantize(CENT))},
            "volume": {"shares": 1000 + minutes, "amount": 100000 + minutes * 100},
            "lot_size": 1, "last_updated": stamp, "maturity_date": None})

    def _bars(self, symbol, params):
        try:
            start, end = date.fromisoformat(params["from"][:10]), date.fromisoformat(params["to"][:10])
        except (KeyError, ValueError):
            return _error(400, "BAD_REQUEST", "from and to are required")
        last = trading_day_before(self.today())
        rows = []
        for back in range(HISTORY_DAYS - 1, -1, -1):
            day = last - timedelta(days=back)
            if not start <= day <= end:
                continue
            # 20:00 UTC is 17:00 in Argentina, the same date.
            stamp = datetime(day.year, day.month, day.day, 20, 0, tzinfo=timezone.utc)
            rows.append({"timestamp": int(stamp.timestamp()),
                         "datetime": stamp.isoformat().replace("+00:00", ".000Z"),
                         **(LAST_BAR if back == 0 else FLAT_BAR)})
        return _envelope({"symbol": symbol, "market": "BCBA", "bars": rows, "total_bars": len(rows)})

    # -- account ------------------------------------------------------------------
    def _balances(self):
        held = sum(((o["quantity"] - o["filled"]) * o["limit"] * BUY_HOLD for o in self.orders.values()
                    if o["side"] == "BUY" and o["status"] == "pending"), Decimal(0))

        def block(t0):
            return {"t0": float(t0), "t1": 0, "t2": 0, "t3": 0}
        zero = {"t0": 0, "t1": 0, "t2": 0, "t3": 0}
        return {"ars": {"currency": "ARS", "totals": block(self.cash), "available": block(self.cash - held),
                        "committed": block(held), "available_for_withdrawal": float(self.cash - held)},
                "usd": {"currency": "USD", "totals": dict(zero), "available": dict(zero),
                        "committed": dict(zero), "available_for_withdrawal": 0}}

    def _positions(self):
        rows = []
        for symbol, qty in sorted(self.positions.items()):
            if qty:
                minimum = self.instruments.get(symbol, {}).get("minimum", 1)
                rows.append({"instrument": {"symbol": symbol, "lot_size": 1, "minimum_quantity": minimum},
                             "quantity": qty,
                             "availability": {"quantity_available": qty, "quantity_held": 0, "quantity_pending": 0}})
        # `account` is the country code: the new API names no account number.
        return {"account": "AR", "currency": "ARS", "positions": rows, "positions_count": len(rows)}

    def _row(self, order):
        filled = order["filled"]
        return {"order_id": order["number"], "ticket_id": order["ticket"], "order_date": _naive(order["changed"]),
                "execution_date": _naive(order["executed_at"]) if filled else "",
                "type": "Compra" if order["side"] == "BUY" else "Venta", "status": order["status"],
                "symbol": order["symbol"], "description": order["symbol"].title(), "asset_type": "STOCKS",
                "term": "T1", "currency": "ARS",
                "order": {"qty": order["quantity"], "price": float(order["limit"]), "amount": 0},
                "executed": {"qty": filled, "price": float(order["limit"]) if filled else 0,
                             "amount": float(order["gross"])}}

    def _operations(self, params, request):
        window = _window(params)
        state = params.get("state")
        if window is None or params.get("country") != "AR" or state not in ("all", "pending"):
            return _error(400, "BAD_REQUEST", "Invalid filters")
        start, end = window
        number = params.get("transaction_id")
        if number is not None:
            self.lookups.append(number)
        return _listing([self._row(o) for o in self.orders.values()
                         if start <= o["created"].astimezone(ART).date() <= end
                         and number in (None, o["number"]) and state in ("all", o["status"])])

    def _activities(self, params, request):
        window = _window(params)
        if window is None or params.get("country") != "AR":
            return _error(400, "BAD_REQUEST", "Invalid filters")
        start, end = window
        return _listing([dict(a) for a in self.activities if start <= date.fromisoformat(a["trade_date"][:10]) <= end])

    # -- orders -------------------------------------------------------------------
    def _order(self, number, symbol, side, quantity, limit, created_at):
        return {"number": number, "symbol": symbol, "side": side, "quantity": quantity, "limit": limit,
                "status": "pending", "created": created_at, "changed": created_at, "filled": 0,
                "gross": Decimal(0), "fees": None, "executed_at": None, "ticket": "0", "charges_posted": False}

    def _number(self) -> str:
        while str(self._next) in self.orders:
            self._next += 1
        number = str(self._next)
        self._next += 1
        return number

    def _problem(self, body) -> str | None:
        if not isinstance(body, dict) or set(body) != ORDER_FIELDS:
            return "Unexpected order fields"
        quantity, price = body["quantity"], body["limit_price"]
        if body["symbol"] not in self.instruments:
            return "Unknown instrument"
        if (body["market_id"], body["order_type"], body["settlement_term"]) != ("BCBA", "limit", "T1"):
            return "Only BCBA limit orders at T1"
        if body["side"] not in ("buy", "sell"):
            return "Unknown side"
        if type(quantity) is not int or quantity <= 0:
            return "Invalid quantity"
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
            return "Invalid limit price"
        if body["due_date"] != self.today().isoformat():
            return "Only day orders"
        return None

    def _place(self, request):
        key = request.headers.get("X-Idempotency-Key")
        try:
            valid = uuid.UUID(key).version == 4
        except (TypeError, ValueError, AttributeError):
            valid = False
        if not valid:
            return _error(400, "BAD_REQUEST", "X-Idempotency-Key must be a UUID v4")
        if key in self.keys:
            return _error(409, "DUPLICATE_REQUEST", "Idempotency key already used")
        self.keys[key] = None
        try:
            body = json.loads(request.content)
        except ValueError:
            body = None
        problem = self._problem(body)
        if problem:
            return _error(422, "INVALID_ORDER", problem)
        side = "BUY" if body["side"] == "buy" else "SELL"
        if side == "SELL" and body["quantity"] > self.positions.get(body["symbol"], 0):
            return _envelope({"successful_purchase": False, "order_id": None,
                              "messages": [{"code": "INSUFFICIENT_HOLDINGS", "message": "Not enough holdings"}]}, 201)
        number = self._number()
        self.keys[key] = number
        self.orders[number] = self._order(number, body["symbol"], side, body["quantity"],
                                          Decimal(str(body["limit_price"])), self.now)
        self.writes.append(("POST", number, side))
        return _envelope({"successful_purchase": True, "messages": [], "order_id": number}, 201)

    def _cancel(self, number):
        order = self.orders.get(number)
        if order is None:
            return _error(404, "NOT_FOUND", "Unknown order")
        if order["status"] != "pending":
            return _error(422, "NOT_CANCELLABLE", "The order is no longer pending")
        # With executions, `completed` short of the request: the rest was cancelled.
        order.update(status="completed" if order["filled"] else "cancelled", changed=self.now)
        self.writes.append(("DELETE", number, order["side"]))
        return _envelope({"order_id": number, "cancelled": True})
