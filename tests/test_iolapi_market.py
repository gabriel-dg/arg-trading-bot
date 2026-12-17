"""Market input from IOL's new API (experimental): quote + depth to the canonical quote,
bars to daily rows. Synthetic payloads and fake or mocked clients only, no network."""
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from test_iolapi import client_for, envelope
from argbot.brokers.iol.iolapi_market import ART, HISTORY_DAYS, IOLApiMarket, bar_rows, minimum_quantity, quote_payload
from argbot.market import inspect_quote
from argbot.market import quote as validate_quote

# One synthetic session afternoon; the quote is 9.875 s old when it is validated.
QUOTE_AT = "2030-03-14T14:00:00.125-03:00"
RECEIVED = datetime(2030, 3, 14, 14, 0, 10, tzinfo=ART)
SHARES = 240


def quote_data(symbol="AAA", at=QUOTE_AT, **over):
    data = {"symbol": symbol, "market": "BCBA", "settlement_term": "T1", "currency": "ARS",
            "prices": {"current": 100, "open": 98, "close": 100, "high": 101, "low": 97, "previous_close": 99},
            "change": {"amount": 1, "percent": 1.01}, "volume": {"shares": SHARES, "amount": 64200},
            "lot_size": 1, "last_updated": at, "maturity_date": None}
    data.update(over)
    return data


def depth_data(symbol="AAA", bids=((99.5, 10), (99, 4)), asks=((100.5, 7),)):
    return {"symbol": symbol, "market": "BCBA", "settlement_term": "T1", "lot_size": 1,
            "last_updated": "2030-03-14T14:00:05-03:00",
            "bids": [{"price": p, "size": s, "position": i + 1} for i, (p, s) in enumerate(bids)],
            "asks": [{"price": p, "size": s, "position": i + 1} for i, (p, s) in enumerate(asks)]}


def asset_data(symbol="AAA", minimum=1):
    return {"symbol": symbol, "trading_info": {"lot_size": 1, "minimum_quantity": minimum,
                                               "minimum_investment": 0}}


class FakeMarketClient:
    """Answers asset, quote and depth reads; counts the asset reads."""

    def __init__(self, minimum=1):
        self.minimum, self.assets = minimum, 0

    def asset(self, symbol):
        self.assets += 1
        return asset_data(symbol, self.minimum)

    def quote(self, symbol):
        return quote_data(symbol)

    def depth(self, symbol):
        return depth_data(symbol)


# -- quote ----------------------------------------------------------------------------

def test_quote_translation_passes_the_unchanged_validator():
    payload = quote_payload(quote_data(), depth_data(), 1, "AAA")
    assert "cantidadOperaciones" not in payload and "volumenNominal" not in payload
    assert payload["fechaHora"] == QUOTE_AT  # the quote's time, never the book's
    assert (payload["plazo"], payload["moneda"], payload["montoOperado"]) == ("t1", "peso_Argentino", 64200)
    assert payload["puntas"][0] == {"cantidadCompra": 10, "precioCompra": 99.5, "precioVenta": 100.5,
                                    "cantidadVenta": 7}
    assert payload["puntas"][1] == {"cantidadCompra": 4, "precioCompra": 99, "precioVenta": 0, "cantidadVenta": 0}
    cot = validate_quote(payload, "AAA", RECEIVED, max_age=60, max_spread=0.05)
    assert (cot["bid"], cot["ask"], cot["ultimoPrecio"]) == ("99.5", "100.5", 100.0)
    assert (cot["bid_size"], cot["ask_size"]) == (10, 7)


def test_book_levels_are_paired_by_position_not_by_list_order():
    depth = depth_data(bids=((99, 4), (99.5, 10)))
    depth["bids"][0]["position"], depth["bids"][1]["position"] = 2, 1
    rows = quote_payload(quote_data(), depth, 1, "AAA")["puntas"]
    assert [(r["precioCompra"], r["cantidadCompra"]) for r in rows] == [(99.5, 10), (99, 4)]


@pytest.mark.parametrize("change,reason", [
    ("symbol", "wrong_symbol"), ("depth_symbol", "wrong_symbol"), ("term", "book_quote_mismatch"),
    ("lot", "book_quote_mismatch"), ("depth_market", "book_quote_mismatch"), ("market", "unsupported_market"),
])
def test_quote_translation_refuses_mismatches(change, reason):
    q, d = quote_data(), depth_data()
    if change == "symbol":
        q["symbol"] = "BBB"
    elif change == "depth_symbol":
        d["symbol"] = "BBB"
    elif change == "term":
        d["settlement_term"] = "T0"
    elif change == "lot":
        d["lot_size"] = 10
    elif change == "depth_market":
        d["market"] = "OTHER"
    elif change == "market":
        q["market"] = d["market"] = "OTHER"
    with pytest.raises(ValueError, match=f"^{reason}$"):
        quote_payload(q, d, 1, "AAA")


def test_minimum_quantity_comes_from_the_asset_and_is_read_once():
    client = FakeMarketClient()
    market = IOLApiMarket(client)
    assert market.quote("AAA")["laminaMinima"] == 1
    market.quote("AAA")
    market.quote("BBB")
    assert client.assets == 2  # once per symbol
    with pytest.raises(ValueError, match="^wrong_symbol$"):
        minimum_quantity(asset_data("BBB"), "AAA")


@pytest.mark.parametrize("minimum", [2, 10])
def test_a_minimum_quantity_above_one_is_refused_by_the_unchanged_validator(minimum):
    """The strict check is kept: such an instrument's quote is refused, so it cannot be
    traded on this API. Prices, amount and book are fine; only the units are refused."""
    for shares in (False, True):
        payload = IOLApiMarket(FakeMarketClient(minimum), count_trades_from_shares=shares).quote("AAA")
        assert payload["laminaMinima"] == minimum
        with pytest.raises(ValueError, match="^unsupported_currency_settlement_units$"):
            validate_quote(payload, "AAA", RECEIVED, max_age=60, max_spread=0.05)
        checks = inspect_quote(payload, "AAA", RECEIVED, max_age=60, max_spread=0.05)["checks"]
        assert checks["identity"] == {"status": "invalid", "reason": "unsupported_currency_settlement_units"}
        assert {name: check["status"] for name, check in checks.items() if name != "identity"} == {
            "source_time": "valid", "trade_values": "valid", "book_structure": "valid"}


def test_the_market_reads_asset_quote_and_depth_over_the_client():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path, dict(request.url.params)))
        kind = request.url.path.rsplit("/", 1)[-1]
        data = {"quote": quote_data("QA0"), "depth": depth_data("QA0")}.get(kind, asset_data("QA0"))
        return httpx.Response(200, json=envelope(data))
    client, http = client_for(handler)
    with http:
        market = IOLApiMarket(client)
        market.quote("QA0")
        market.quote("QA0")
    assert seen == [("GET", "/broker/assets/QA0", {"market": "BCBA"}),
                    ("GET", "/broker/market-data/QA0/quote", {"market": "BCBA", "term": "T1"}),
                    ("GET", "/broker/market-data/QA0/depth", {"market": "BCBA", "term": "T1"}),
                    ("GET", "/broker/market-data/QA0/quote", {"market": "BCBA", "term": "T1"}),
                    ("GET", "/broker/market-data/QA0/depth", {"market": "BCBA", "term": "T1"})]


def test_set_priority_reaches_the_budget_when_there_is_one():
    budget = type("Budget", (), {"priority": set()})()
    IOLApiMarket(FakeMarketClient(), budget).set_priority(["AAA", "BBB"])
    assert budget.priority == {"AAA", "BBB"}
    IOLApiMarket(FakeMarketClient()).set_priority(["AAA"])  # no budget: nothing to do


# -- bars -----------------------------------------------------------------------------

def bars(days, symbol="AAA", hour_utc=21):
    rows = []
    for i, day in enumerate(days):
        stamp = datetime(day.year, day.month, day.day, hour_utc, 0, 3, tzinfo=timezone.utc)
        rows.append({"timestamp": int(stamp.timestamp()), "datetime": stamp.isoformat().replace("+00:00", ".000Z"),
                     "open": 100 + i, "high": 102 + i, "low": 99 + i, "close": 101 + i, "volume": 1000 + i})
    return {"symbol": symbol, "market": "BCBA", "bars": rows, "total_bars": len(rows)}


def test_bars_are_labelled_by_the_argentine_date():
    late = bars([date(2030, 3, 14)], hour_utc=2)  # 02:00 UTC on the 14th is the 13th in Argentina
    row = bar_rows(late, "AAA")[0]
    assert row["fechaHora"] == "2030-03-13T23:00:03-03:00"
    assert (row["apertura"], row["maximo"], row["minimo"], row["ultimoPrecio"], row["volumenNominal"]) == (
        100, 102, 99, 101, 1000)
    evening = bars([date(2030, 3, 14)], hour_utc=21)
    assert bar_rows(evening, "AAA")[0]["fechaHora"] == "2030-03-14T18:00:03-03:00"


def test_bar_times_with_any_fraction_parse_and_a_time_without_offset_is_refused():
    one = bars([date(2030, 3, 14)])
    one["bars"][0]["datetime"] = "2030-03-14T21:00:03.5Z"  # Python 3.10 alone would reject it
    assert bar_rows(one, "AAA")[0]["fechaHora"] == "2030-03-14T18:00:03.500000-03:00"
    one["bars"][0]["datetime"] = "2030-03-14T21:00:03"
    with pytest.raises(ValueError, match="^bar_time_without_offset$"):
        bar_rows(one, "AAA")


@pytest.mark.parametrize("change,reason", [("count", "incomplete_bars"), ("not_list", "incomplete_bars"),
                                           ("symbol", "wrong_symbol")])
def test_incomplete_or_foreign_bars_are_refused(change, reason):
    raw = bars([date(2030, 3, 13), date(2030, 3, 14)])
    if change == "count":
        raw["total_bars"] = 3
    elif change == "not_list":
        raw["bars"] = {"0": raw["bars"][0]}
    else:
        raw["symbol"] = "BBB"
    with pytest.raises(ValueError, match=f"^{reason}$"):
        bar_rows(raw, "AAA")


def test_history_through_the_unchanged_daily_validator():
    days = [date(2030, 1, 1) + timedelta(days=i) for i in range(60)]
    session = days[-1] + timedelta(days=1)

    class Client:
        def bars(self, symbol, start, end):
            assert (end - start).days == HISTORY_DAYS == 150 and end == session
            if symbol == "BBB":
                return bars(days[-10:], symbol)
            if symbol == "CCC":
                return bars(days, "ZZZ")  # another symbol's answer
            return bars(days + [session], symbol)  # the session's own bar is not history
    market = IOLApiMarket(Client())
    result, excluded = market.history(["AAA", "BBB", "CCC"], session, days[-1])
    assert set(result) == {"AAA"}
    assert len(result["AAA"]) == 60 and result["AAA"][-1]["fecha"] == days[-1]
    assert result["AAA"][-1]["volumen"] == 1059.0
    assert excluded == {"BBB": "insufficient_or_stale_history", "CCC": "ValueError"}
    assert market.history_diagnostics["AAA"]["usable_suffix_days"] == 60
