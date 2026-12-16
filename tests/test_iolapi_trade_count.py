"""The broker_api switch and the opt-in trade count of the experimental new API.

broker_api is "v2" (the default, also when absent) or "iolapi". The new API has no
trade count: only with count_trades_from_shares, valid on iolapi alone, does its
volume.shares (shares, not trades) stand in for cantidadOperaciones in the entry
liquidity rule. Off (the default) the quote carries no count and that rule admits no
entry. Synthetic configuration and payloads, fake clients, no network.
"""
import json
from pathlib import Path

import pytest

from test_iolapi_market import RECEIVED, SHARES, FakeMarketClient, depth_data, quote_data
from test_operational_candidate import config as candidate_config
from argbot.brokers.iol.iolapi_market import IOLApiMarket, quote_payload
from argbot.market import quote as validate_quote
from argbot.strategy.candidate import BROKER_APIS, liquid_enough, validate_config

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "configs" / "examples" / "strategy.example.json"
FIXTURE = ROOT / "tests" / "fixtures" / "candidate.json"
KEYS = ("broker_api", "count_trades_from_shares")
# RECEIVED is 14:00:10, so 180 minutes and 10 seconds since 11:00.
LIQUIDITY = {"since": "11:00", "min_trades_per_minute": 1.0}


def config(**over):
    cfg = candidate_config("synthetic-account")
    cfg.update(over)
    return cfg


# -- the configuration keys --------------------------------------------------------------

def test_the_defaults_are_v2_with_the_trade_count_off():
    for path in (EXAMPLE, FIXTURE):
        assert not set(KEYS) & set(json.loads(path.read_text(encoding="utf-8")))
    example = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    example.update(account_id="synthetic-account", assigned_capital="50000")
    validate_config(example)
    assert BROKER_APIS == ("v2", "iolapi")
    assert IOLApiMarket(FakeMarketClient()).count_trades_from_shares is False
    assert "cantidadOperaciones" not in quote_payload(quote_data(), depth_data(), 1, "AAA")
    # Absent means v2: the option is refused exactly as with an explicit v2.
    for cfg in (config(count_trades_from_shares=True), config(broker_api="v2", count_trades_from_shares=True)):
        with pytest.raises(ValueError, match="needs the new API"):
            validate_config(cfg)


@pytest.mark.parametrize("over", [{}, {"broker_api": "v2"}, {"broker_api": "iolapi"},
                                  {"count_trades_from_shares": False},
                                  {"broker_api": "v2", "count_trades_from_shares": False},
                                  {"broker_api": "iolapi", "count_trades_from_shares": False},
                                  {"broker_api": "iolapi", "count_trades_from_shares": True}])
def test_supported_combinations_validate(over):
    validate_config(config(**over))


@pytest.mark.parametrize("value", ["v3", "IOLAPI", "V2", "", None, 2, True])
def test_an_unknown_api_is_refused(value):
    with pytest.raises(ValueError, match="^Unsupported broker API$"):
        validate_config(config(broker_api=value))


@pytest.mark.parametrize("value", ["yes", "true", 1, 0, None])
def test_the_trade_count_option_is_a_boolean(value):
    with pytest.raises(ValueError, match="^Unsupported trade count source$"):
        validate_config(config(broker_api="iolapi", count_trades_from_shares=value))


# -- the mapping -------------------------------------------------------------------------

def test_off_the_quote_has_no_trade_count_and_the_liquidity_rule_refuses_the_entry():
    payload = IOLApiMarket(FakeMarketClient()).quote("AAA")
    assert "cantidadOperaciones" not in payload
    cot = validate_quote(payload, "AAA", RECEIVED, max_age=60, max_spread=0.05)  # still valid for prices and stops
    assert "cantidadOperaciones" not in cot
    assert liquid_enough({"entry_liquidity": LIQUIDITY}, cot, RECEIVED) is False
    assert liquid_enough({}, cot, RECEIVED) is True  # without the rule nothing changes


def test_on_the_quote_carries_volume_shares_as_the_trade_count():
    payload = IOLApiMarket(FakeMarketClient(), count_trades_from_shares=True).quote("AAA")
    assert payload["cantidadOperaciones"] == quote_data("AAA")["volume"]["shares"] == SHARES
    cot = validate_quote(payload, "AAA", RECEIVED, max_age=60, max_spread=0.05)
    assert cot["cantidadOperaciones"] == SHARES  # the validated quote keeps it for the rule
    assert liquid_enough({"entry_liquidity": LIQUIDITY}, cot, RECEIVED) is True
    # The rule still judges the number: 240 in about 180 minutes is below 2 a minute.
    assert liquid_enough({"entry_liquidity": dict(LIQUIDITY, min_trades_per_minute=2.0)}, cot, RECEIVED) is False


def test_the_option_copies_shares_and_nothing_else():
    off = quote_payload(quote_data(), depth_data(), 1, "AAA")
    on = quote_payload(quote_data(), depth_data(), 1, "AAA", count_trades_from_shares=True)
    assert set(on) - set(off) == {"cantidadOperaciones"}
    assert {k: v for k, v in on.items() if k != "cantidadOperaciones"} == off
    assert on["montoOperado"] == quote_data()["volume"]["amount"]  # the amount is not the count
