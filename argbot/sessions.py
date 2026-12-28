"""BCBA trading days for the operational path: the yearly holidays plus later-announced closures.

`argbot/exchange.py` keeps the yearly holiday list, which the lab also reads; a closure the
market announces during the year is added here, where only the operational bot reads it.

The helpers that count or walk days know only the listed closures, so past the reviewed range
they take every weekday as open. Entry points call require_reviewed before relying on them.
"""
from datetime import date, timedelta

from argbot.exchange import FERIADOS_BCBA

# Extraordinary closures announced after the yearly holiday calendar was published.
EXTRAORDINARY_CLOSURES = frozenset({date(2026, 11, 9), date(2026, 11, 10)})
CLOSED = FERIADOS_BCBA | EXTRAORDINARY_CLOSURES
# Range whose closures were reviewed, both ends included. It is explicit on purpose: listing a
# date does not approve its year. It ends before the 20 November 2027 holiday, whose observed
# date is undecided. Move it only after listing every closure up to the new date.
REVIEWED_FROM = date(2026, 1, 1)
REVIEWED_THROUGH = date(2027, 11, 18)


def is_reviewed(day):
    return REVIEWED_FROM <= day <= REVIEWED_THROUGH


def require_reviewed(day):
    """Fail closed on a day outside the reviewed calendar, whether or not it looks open."""
    if not is_reviewed(day):
        raise ValueError(f"{day.isoformat()} is outside the reviewed calendar ({REVIEWED_FROM.isoformat()} to "
                         f"{REVIEWED_THROUGH.isoformat()}); add BYMA's closures and move REVIEWED_THROUGH "
                         "in argbot/sessions.py")


def is_trading_day(day):
    return day.weekday() < 5 and day not in CLOSED


def trading_day_before(day):
    day -= timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def trading_day_after(day):
    day += timedelta(days=1)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def trading_days_between(start, end):
    """Trading days in (start, end], as market.ruedas_entre counts them."""
    count = 0
    while start < end:
        start += timedelta(days=1)
        count += is_trading_day(start)
    return count
