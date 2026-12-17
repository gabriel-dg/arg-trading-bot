"""Market input from IOL's new API, translated to the canonical quote and history shapes.

EXPERIMENTAL, like the rest of the iolapi adapter. The broker-neutral validators in
argbot.market (quote, daily_rows), the candidate and the quote evidence keep working
unchanged: this module only renames fields the new API returns. It never fills a
field the API does not give:
- `laminaMinima` comes from /broker/assets/{symbol} (trading_info.minimum_quantity),
  read once per symbol and process. The quote validator accepts only 1, as with v2.
  Some instruments answer a larger value there; their quotes are refused
  (unsupported_currency_settlement_units), so they cannot be traded on this API.
  Whether that value is a lot multiple that sizing must round to or a minimum
  order size is not established, so the strict check is kept as it is;
- `cantidadOperaciones` stays absent unless `count_trades_from_shares` is set. The
  new API has no trade count. With the option on, volume.shares (shares traded, not
  trades) is copied into it; the entry liquidity rule, the quote evidence and the
  advisor's "trades" field then carry shares. Off (the default), the entry liquidity
  rule, if configured, admits no entry;
- `volumenNominal` stays absent from quotes (the new quote has no nominal volume);
  daily bars carry it as `volume`.
- `fechaHora` is the quote's last_updated. The book comes from /depth, a second
  request with its own last_updated, which is not copied: the candidate accepts a
  book-only change at an equal fechaHora, and an extra changing field would turn
  that into a rejected duplicate. Book freshness stays unknown, as with v2.
"""
from __future__ import annotations

from datetime import date, timedelta
from zoneinfo import ZoneInfo

from argbot.execution import parse_timestamp
from argbot.market import daily_rows

ART = ZoneInfo("America/Argentina/Buenos_Aires")
HISTORY_DAYS = 150
CURRENCIES = {"ARS": "peso_Argentino"}


def _same(value, expected, reason):
    if value != expected:
        raise ValueError(reason)


def minimum_quantity(asset: dict, symbol: str):
    _same(asset["symbol"], symbol, "wrong_symbol")
    return asset["trading_info"]["minimum_quantity"]


def _book(depth: dict) -> list:
    """Canonical `puntas` rows, paired by level. A missing side at a level is 0, which
    the book validator discards, as v2 rows with an empty side."""
    bids = sorted(depth["bids"], key=lambda r: r["position"])
    asks = sorted(depth["asks"], key=lambda r: r["position"])
    rows = []
    for i in range(max(len(bids), len(asks))):
        bid = bids[i] if i < len(bids) else {"price": 0, "size": 0}
        ask = asks[i] if i < len(asks) else {"price": 0, "size": 0}
        rows.append({"cantidadCompra": bid["size"], "precioCompra": bid["price"],
                     "precioVenta": ask["price"], "cantidadVenta": ask["size"]})
    return rows


def quote_payload(quote: dict, depth: dict, minimum, symbol: str, *,
                  count_trades_from_shares: bool = False) -> dict:
    _same(quote["symbol"], symbol, "wrong_symbol")
    _same(depth["symbol"], symbol, "wrong_symbol")
    _same(depth["market"], quote["market"], "book_quote_mismatch")
    _same(depth["settlement_term"], quote["settlement_term"], "book_quote_mismatch")
    _same(depth["lot_size"], quote["lot_size"], "book_quote_mismatch")
    if quote["market"] != "BCBA":
        raise ValueError("unsupported_market")
    prices, volume = quote["prices"], quote["volume"]
    term = quote["settlement_term"]
    payload = {
        "simbolo": quote["symbol"],
        "fechaHora": quote["last_updated"],
        "moneda": CURRENCIES.get(quote["currency"], quote["currency"]),
        "plazo": term.lower() if isinstance(term, str) else term,
        "lote": quote["lot_size"],
        "laminaMinima": minimum,
        "ultimoPrecio": prices["current"],
        "apertura": prices["open"],
        "maximo": prices["high"],
        "minimo": prices["low"],
        "cierreAnterior": prices["previous_close"],
        "variacion": quote["change"]["percent"],
        "montoOperado": volume["amount"],
        "puntas": _book(depth),
    }
    if count_trades_from_shares:
        # Shares, not trades: see the module docstring.
        payload["cantidadOperaciones"] = volume["shares"]
    return payload


def bar_rows(bars: dict, symbol: str) -> list:
    """Canonical history rows. The day is the bar's date in Argentina, not its UTC date."""
    _same(bars["symbol"], symbol, "wrong_symbol")
    rows = bars["bars"]
    if not isinstance(rows, list) or bars.get("total_bars", len(rows)) != len(rows):
        raise ValueError("incomplete_bars")
    result = []
    for bar in rows:
        stamp = parse_timestamp(bar["datetime"])
        if stamp.tzinfo is None:
            raise ValueError("bar_time_without_offset")
        result.append({"fechaHora": stamp.astimezone(ART).isoformat(), "apertura": bar["open"],
                       "maximo": bar["high"], "minimo": bar["low"], "ultimoPrecio": bar["close"],
                       "volumenNominal": bar["volume"]})
    return result


class IOLApiMarket:
    """Same interface as argbot.brokers.iol.market.IOLMarket."""

    def __init__(self, client, budget=None, *, count_trades_from_shares: bool = False):
        self.client = client
        self.budget = budget
        self.count_trades_from_shares = count_trades_from_shares
        self._minimum = {}
        self.history_diagnostics = {}

    def set_priority(self, symbols):
        if self.budget is not None:
            self.budget.priority = set(symbols)

    def quote(self, symbol: str) -> dict:
        if symbol not in self._minimum:
            self._minimum[symbol] = minimum_quantity(self.client.asset(symbol), symbol)
        return quote_payload(self.client.quote(symbol), self.client.depth(symbol),
                             self._minimum[symbol], symbol,
                             count_trades_from_shares=self.count_trades_from_shares)

    def history(self, symbols, session_date: date, previous_session: date):
        result, excluded = {}, {}
        self.history_diagnostics = {}
        for symbol in symbols:
            try:
                raw = bar_rows(self.client.bars(symbol, session_date - timedelta(days=HISTORY_DAYS),
                                                session_date), symbol)
                self.history_diagnostics[symbol] = {}
                result[symbol] = daily_rows(raw, session_date, previous_session,
                                            audit=self.history_diagnostics[symbol])
            except Exception as exc:
                allowed = {"insufficient_or_stale_history", "conflicting_daily_summary"}
                excluded[symbol] = str(exc) if type(exc) is ValueError and str(exc) in allowed else type(exc).__name__
        return result, excluded
