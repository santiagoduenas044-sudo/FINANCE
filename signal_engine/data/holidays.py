"""The US market's short and closed days, worked out from their rules (no
outside calendar needed): Nasdaq / S&P futures stop at 13:00 ET on most
holidays and at 13:15 ET the days before July 4 and Christmas and the day
after Thanksgiving. On those days the bots take no trade from 12:00 and are
flat at 12:55; before this, an open trade was stuck until the next session.
"""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache

LAST_ENTRY = "12:00"        # no new trade from here on a short day
FLAT = "12:55"              # and whatever is open is closed here
REOPEN = "18:00"            # the next session: a normal night again


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    return d + timedelta(days=(weekday - d.weekday()) % 7 + 7 * (n - 1))


def _observed(d: date) -> date:
    return d - timedelta(days=1) if d.weekday() == 5 else d + timedelta(days=1) if d.weekday() == 6 else d


def _easter(y: int) -> date:
    a, b, c = y % 19, y // 100, y % 100
    d, e, f = b // 4, b % 4, (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    p = h + m - 7 * n + 114
    return date(y, p // 31, p % 31 + 1)


@lru_cache(maxsize=64)
def special_days(year: int) -> dict[date, tuple[str | None, str]]:
    """{day: (time it stops ET, or None = closed all day, name)}."""
    memorial = date(year, 5, 31)
    memorial -= timedelta(days=memorial.weekday())
    thanks = _nth(year, 11, 3, 4)
    out: dict[date, tuple[str | None, str]] = {
        _nth(year, 1, 0, 3): ("13:00", "Día de Martin Luther King"),
        _nth(year, 2, 0, 3): ("13:00", "Día de los Presidentes"),
        memorial: ("13:00", "Memorial Day"),
        _nth(year, 9, 0, 1): ("13:00", "Labor Day"),
        thanks: ("13:00", "Acción de Gracias"),
        thanks + timedelta(days=1): ("13:15", "Día después de Acción de Gracias"),
    }
    if year >= 2022:
        out[_observed(date(year, 6, 19))] = ("13:00", "Juneteenth")
    july4 = _observed(date(year, 7, 4))
    if date(year, 7, 3).weekday() < 4:              # Monday to Thursday: the eve is short
        out[date(year, 7, 3)] = ("13:15", "Víspera del 4 de julio")
    out[july4] = ("13:00", "4 de julio")
    if date(year, 12, 24).weekday() < 5:
        out[date(year, 12, 24)] = ("13:15", "Nochebuena")
    out[_easter(year) - timedelta(days=2)] = (None, "Viernes Santo")
    out[_observed(date(year, 12, 25))] = (None, "Navidad")
    # a Saturday January 1 is not moved to the Friday before
    ny = date(year, 1, 1)
    if ny.weekday() != 5:
        out[_observed(ny)] = (None, "Año Nuevo")
    return out


def special(day) -> tuple[str | None, str] | None:
    """(stop time or None = closed, name) of a special day; None = normal."""
    d = date(day.year, day.month, day.day)
    return special_days(d.year).get(d)


def is_short(day) -> bool:
    s = special(day)
    return bool(s and s[0])


def entries_over(ts) -> bool:
    """A short day from 12:00 until the 18:00 reopen: no new trades."""
    return LAST_ENTRY <= ts.strftime("%H:%M") < REOPEN and is_short(ts)


def must_be_flat(ts) -> bool:
    """A short day from 12:55 until the 18:00 reopen: close what is open."""
    return FLAT <= ts.strftime("%H:%M") < REOPEN and is_short(ts)


def notice(day) -> tuple[str, str] | None:
    """(title, text) for Discord on a special weekday."""
    s = special(day)
    if s is None or day.weekday() >= 5:
        return None
    stop, name = s
    if stop is None:
        return f"🚫 Mercado cerrado hoy · {name}", "Hoy no hay operaciones. Los bots vuelven en la próxima sesión."
    return (f"⏰ Hoy el mercado cierra antes · {name}",
            f"El NQ para a las **{stop}** (hora de NY).\n"
            "• Los bots solo entran hasta las **12:00**.\n"
            "• Lo que siga abierto se cierra a las **12:55**.\n"
            "Suele haber poco movimiento: cuidado si operas a mano.")
