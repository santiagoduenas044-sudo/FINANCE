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
    why: str = ""                # vuelve / cierre
    best: float = 0.0            # points in favour / against while it was open
    worst: float = 0.0

    @property
    def points(self) -> float:
        return self.side * (self.exit - self.entry)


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


def simulate(m1: pd.DataFrame, mult: float = MULT, every: int = EVERY, days: int = DAYS,
             short_days: bool = True) -> list[Trade]:
    """Every trade on 1-minute bars (New York time, no zone), filled at the open
    of the minute after each decision, before costs."""
    mins = m1.index.hour * 60 + m1.index.minute
    rth = m1[(mins >= OPEN) & (mins < 960)]
    out: list[Trade] = []
    past: list[Day] = []
    for _, bars in rth.groupby(rth.index.normalize()):
        d = Day(bars)
        if d.open is None:
            continue
        if len(past) > days:
            out += _one_day(d, past, mult, every, short_days and is_short(d.date), days)
        past = [*past[-days:], d]
    return out


def _one_day(d: Day, past: list[Day], mult, every, short, days) -> list[Trade]:
    out: list[Trade] = []
    t: Trade | None = None
    last, flat = (SHORT_LAST, SHORT_FLAT) if short else (LAST, FLAT)
    o, h, lo = (d.bars[c].to_numpy(float) for c in ("open", "high", "low"))
    prev = past[-1].close[-1]
    end = min(int(np.searchsorted(d.minute, flat)), len(o) - 1)

    def leave(i: int, why: str) -> None:
        t.closed, t.exit, t.why = d.bars.index[i], float(o[i]), why
        a = int(d.bars.index.searchsorted(t.opened))
        up, dn = h[a:max(i, a + 1)].max() - t.entry, t.entry - lo[a:max(i, a + 1)].min()
        t.best, t.worst = (up, dn) if t.side > 0 else (dn, up)
        out.append(t)

    for minute in range(FIRST, 955, every):
        i = int(np.searchsorted(d.minute, minute))
        if i >= end or d.minute[i] != minute:
            continue
        price, vwap = d.at(minute)
        reach = float(np.mean([p.reach(minute) for p in past[-days:]]))
        top, bottom = band(d.open, prev, reach, mult)
        side = t.side if t else 0
        want = decide(side, price, vwap, top, bottom)
        if t and want != side:
            leave(i, "vuelve")
            t = None
        if want and t is None and minute <= last:
            t = Trade(want, d.bars.index[i], float(o[i]), max(top, vwap) if want > 0 else min(bottom, vwap))
    if t:
        leave(end, "cierre")
    return out
