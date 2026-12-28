"""argbot/exchange.py: BCBA price ticks and the holiday calendar."""

from datetime import date

from argbot.exchange import FERIADOS_BCBA, round_precio, ruedas_entre


def test_round_precio_por_rango():
    assert round_precio(23456.0) == 23455.0    # tick $5
    assert round_precio(1500.3) == 1500.0      # tick $1
    assert round_precio(150.30) == 150.50      # tick $0.50
    assert round_precio(47.97) == 47.95        # tick $0.05
    assert round_precio(5.123) == 5.12         # tick $0.01


def test_round_precio_limites_de_rango():
    assert round_precio(100.24) == 100.0       # justo arriba de 100 usa tick 0.50
    assert round_precio(99.97) == 99.95        # justo abajo usa tick 0.05


def test_the_listed_closures_of_2027_and_the_last_day_of_2026():
    assert date(2026, 12, 31) in FERIADOS_BCBA
    assert sorted(d for d in FERIADOS_BCBA if d.year == 2027) == [
        date(2027, 1, 1), date(2027, 2, 8), date(2027, 2, 9), date(2027, 3, 24), date(2027, 3, 26),
        date(2027, 4, 2), date(2027, 5, 25), date(2027, 6, 21), date(2027, 7, 9), date(2027, 8, 16),
        date(2027, 10, 11), date(2027, 12, 8)]


def test_ruedas_entre_skips_the_closures_around_new_year():
    assert ruedas_entre(date(2026, 12, 30), date(2027, 1, 3)) == 0
    assert ruedas_entre(date(2026, 12, 30), date(2027, 1, 4)) == 1
