"""TENDENCIA (Set up 29): follow the days that move more than usual.

Every day has a normal reach at each time: how far from the open the price
was at that time, on average over the last 14 days. At 10:00 and every 30
minutes, with the candle already closed:
  * above the top of that band and above the day's VWAP: buy;
  * below the bottom and below the VWAP: sell short;
  * in a trade: out when the price comes back inside the band or crosses the
    VWAP. No fixed target: it stays while the move lasts, until 15:55.
No new entry after 15:30. On short days, none from 12:00 and flat at 12:55.

The band starts at the open or at yesterday's close, whichever is farther out,
so an opening gap has to be left behind too. This is the published "noise
area" idea with its usual numbers (14 days, 30 minutes, x1): they were not
picked from our results. Written apart from strategy_lab.trend_band on
purpose: a test checks that both make the same trades.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .data.holidays import is_short

NAME = "Set up 29 · TENDENCIA"
NUMBER = 29
DAYS, EVERY, MULT = 14, 30, 1.0
OPEN, FIRST, LAST, FLAT = 570, 600, 930, 955          # minutes of the day: 9:30, 10:00, 15:30, 15:55
SHORT_LAST, SHORT_FLAT = 719, 775                     # 11:59, 12:55


@dataclass
class Trade:
    side: int                    # 1 buy, -1 sell short
    opened: pd.Timestamp
    entry: float
    line: float                  # where it would have left when it entered
    closed: pd.Timestamp | None = None
    exit: float | None = None
    why: str = ""                # vuelve / cierre / stop
    best: float = 0.0            # points in favour / against while it was open
    worst: float = 0.0

    @property
    def points(self) -> float:
        return self.side * (self.exit - self.entry)


@dataclass(frozen=True)
class Extra:
    """Changes that are being TESTED (scripts/mejorar.py). Set up 29 uses none."""
    stop: float | None = None    # fixed stop, % of the entry price
    even: float | None = None    # stop to the entry once it is this % in favour
    one: bool = False            # one entry a day
    last: int = LAST             # last minute it may enter
    late: int = 0                # minutes between the look and the order, by hand


def band(open_: float, prev_close: float, reach: float, mult: float = MULT) -> tuple[float, float]:
    return max(open_, prev_close) * (1 + mult * reach), min(open_, prev_close) * (1 - mult * reach)


def decide(side: int, price: float, vwap: float, top: float, bottom: float) -> int:
    """The position to hold from now on (1, -1 or 0), given the one it has."""
    if side > 0 and price >= max(top, vwap):
        return 1
    if side < 0 and price <= min(bottom, vwap):
        return -1
    if price > top and price > vwap:
        return 1
    if price < bottom and price < vwap:
        return -1
    return 0


class Day:
    """One day session, minute by minute (each bar at the minute it opens)."""

    def __init__(self, bars: pd.DataFrame):
        t = bars.index
        self.minute = np.asarray(t.hour * 60 + t.minute)
        self.bars, self.date = bars, t[0].normalize()
        self.open = float(bars["open"].iloc[0]) if self.minute[0] <= OPEN + 5 else None
        self.close = bars["close"].to_numpy(float)
        typical = (bars["high"] + bars["low"] + bars["close"]).to_numpy(float) / 3
        weight = np.maximum(bars["volume"].to_numpy(float), 1.0)
        self.vwap = np.cumsum(typical * weight) / np.cumsum(weight)

    def at(self, minute: int) -> tuple[float, float] | None:
        """(price, VWAP) known at `minute`: the last bar that has closed."""
        i = int(np.searchsorted(self.minute, minute)) - 1
        return (self.close[i], self.vwap[i]) if i >= 0 else None

    def reach(self, minute: int) -> float:
        return abs(self.at(minute)[0] / self.open - 1)


def sessions(m1: pd.DataFrame, days: int = DAYS) -> list[tuple[Day, list[Day]]]:
    """[(day, the days before it)] of every day that can be traded."""
    mins = m1.index.hour * 60 + m1.index.minute
    rth = m1[(mins >= OPEN) & (mins < 960)]
    out, past = [], []
    for _, bars in rth.groupby(rth.index.normalize()):
        d = Day(bars)
        if d.open is None:
            continue
        if len(past) > days:
            out.append((d, past))
        past = [*past[-days:], d]
    return out


def simulate(m1: pd.DataFrame, mult: float = MULT, every: int = EVERY, days: int = DAYS,
             short_days: bool = True, extra: Extra = Extra(), ready: list | None = None) -> list[Trade]:
    """Every trade on 1-minute bars (New York time, no zone), filled at the open
    of the minute after each decision, before costs. `ready`: sessions(m1),
    to try several `extra` without preparing the days again."""
    return [t for d, past in (sessions(m1, days) if ready is None else ready)
            for t in _one_day(d, past, mult, every, short_days and is_short(d.date), days, extra)]


def _one_day(d: Day, past: list[Day], mult, every, short, days, x: Extra = Extra()) -> list[Trade]:
    out: list[Trade] = []
    t: Trade | None = None
    last, flat = (min(SHORT_LAST, x.last), SHORT_FLAT) if short else (x.last, FLAT)
    o, h, lo = (d.bars[c].to_numpy(float) for c in ("open", "high", "low"))
    prev = past[-1].close[-1]
    end = min(int(np.searchsorted(d.minute, flat)), len(o) - 1)
    seen = 0                                      # first minute the stop has not been checked on
    even = False

    def leave(i: int, why: str, price: float | None = None) -> None:
        t.closed, t.exit, t.why = d.bars.index[i], float(o[i]) if price is None else price, why
        a = int(d.bars.index.searchsorted(t.opened))
        z = max(i + (price is not None), a + 1)
        up, dn = h[a:z].max() - t.entry, t.entry - lo[a:z].min()
        t.best, t.worst = (up, dn) if t.side > 0 else (dn, up)
        if price is not None:                     # the stop minute may have gone further, but we were out
            t.worst = max(min(t.worst, -t.points), 0.0) if not even else t.worst
        out.append(t)

    def stopped(i: int) -> bool:
        """Did the stop go in the minutes before `i`? A jump fills at the open."""
        nonlocal seen, even
        if x.stop is None and x.even is None:
            return False
        for k in range(seen, i):
            stop = t.entry if even else None if x.stop is None else t.entry * (1 - t.side * x.stop / 100)
            if stop is not None and ((lo[k] <= stop) if t.side > 0 else (h[k] >= stop)):
                leave(k, "stop", float(min(stop, o[k]) if t.side > 0 else max(stop, o[k])))
                return True
            if x.even is not None and t.side * ((h[k] if t.side > 0 else lo[k]) / t.entry - 1) >= x.even / 100:
                even = True                       # from the next minute on
        seen = i
        return False

    for minute in range(FIRST, 955, every):
        i = int(np.searchsorted(d.minute, minute))
        if i >= end or d.minute[i] != minute:
            continue
        j = i + x.late                            # when the order is really in
        if t and stopped(i):
            t = None
        price, vwap = d.at(minute)
        reach = float(np.mean([p.reach(minute) for p in past[-days:]]))
        top, bottom = band(d.open, prev, reach, mult)
        side = t.side if t else 0
        want = decide(side, price, vwap, top, bottom)
        if t and want != side and j < end:        # its stop may still go before the hand
            if not stopped(j):
                leave(j, "vuelve")
            t = None
        if want and t is None and minute <= last and j < end and not (x.one and out):
            t = Trade(want, d.bars.index[j], float(o[j]), max(top, vwap) if want > 0 else min(bottom, vwap))
            seen, even = j, False
    if t and not stopped(end):
        leave(end, "cierre")
    return out
