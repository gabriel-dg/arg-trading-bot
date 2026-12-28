"""BCBA market constants and helpers: the holiday calendar, session counting and price ticks.

The list covers 2026 and 2027. Update it every year from BYMA's official calendar, together
with REVIEWED_THROUGH in `argbot/sessions.py`. List only days without trading: BYMA may trade
on a non-working day set for tourism, and a false closure breaks the next session's history.
"""

from __future__ import annotations

from datetime import date, timedelta

# Weekday closures. Holidays falling on a weekend may be left out: they change nothing.
FERIADOS_BCBA: frozenset[date] = frozenset({
    date(2026,  1,  1),   # Año Nuevo
    date(2026,  2, 16),   # Carnaval
    date(2026,  2, 17),   # Carnaval
    date(2026,  3, 24),   # Día de la Memoria
    date(2026,  4,  2),   # Día del Veterano y los Caídos en Malvinas
    date(2026,  4,  3),   # Viernes Santo
    date(2026,  5,  1),   # Día del Trabajador
    date(2026,  5, 25),   # Revolución de Mayo
    date(2026,  6, 15),   # Güemes (trasladado del 17/mié al lunes 15)
    date(2026,  6, 20),   # Paso a la Inmortalidad del Gral. Belgrano
    date(2026,  7,  9),   # Independencia
    date(2026,  8, 17),   # Paso a la Inmortalidad del Gral. San Martín
    date(2026, 10, 12),   # Día del Respeto a la Diversidad Cultural
    date(2026, 11, 23),   # Día de la Soberanía Nacional (trasladado del 20/vie al lunes 23)
    date(2026, 12,  8),   # Inmaculada Concepción de María
    date(2026, 12, 25),   # Navidad
    date(2026, 12, 31),   # BYMA: no trading or settlement
    # 2027. Thursday 25 March (Jueves Santo) trades. The 20 November holiday is undecided
    # and is not listed: REVIEWED_THROUGH in argbot/sessions.py stops before it.
    date(2027,  1,  1),   # Año Nuevo
    date(2027,  2,  8),   # Carnaval
    date(2027,  2,  9),   # Carnaval
    date(2027,  3, 24),   # Día de la Memoria
    date(2027,  3, 26),   # Viernes Santo
    date(2027,  4,  2),   # Día del Veterano y los Caídos en Malvinas
    date(2027,  5, 25),   # Revolución de Mayo
    date(2027,  6, 21),   # Güemes (moved from Thursday 17 June)
    date(2027,  7,  9),   # Independencia
    date(2027,  8, 16),   # Paso a la Inmortalidad del Gral. San Martín (moved from Tuesday 17)
    date(2027, 10, 11),   # Día del Respeto a la Diversidad Cultural (moved from Tuesday 12)
    date(2027, 12,  8),   # Inmaculada Concepción de María (after REVIEWED_THROUGH)
})


def ruedas_entre(desde: date, hasta: date) -> int:
    """Ruedas BCBA transcurridas en (desde, hasta]: días hábiles no feriados posteriores
    a `desde` hasta `hasta` inclusive. 0 si hasta <= desde. El día de entrada no cuenta."""
    n, d = 0, desde
    while d < hasta:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in FERIADOS_BCBA:
            n += 1
    return n


def round_precio(price: float) -> float:
    """Redondea al tick mínimo BCBA según rango de precio."""
    if price >= 10000: tick = 5.0
    elif price >= 1000: tick = 1.0
    elif price >= 100:  tick = 0.5
    elif price >= 10:   tick = 0.05
    else:               tick = 0.01
    return round(round(price / tick) * tick, 2)
