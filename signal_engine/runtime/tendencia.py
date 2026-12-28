"""TENDENCIA live, on paper (Set up 29): the rules of signal_engine/trend.py on
the live bot's own bars. Same Day, band and decide as its backtest; a test
checks that minute by minute it makes the backtest's trades.

What is different from a backtest, because it is live:
  * it needs each of the last 14 days' reach and the live bars go back 5, so
    it keeps them in `days.json` and asks Yahoo's 5-minute candles (one month)
    for the ones it is missing;
  * an entry seen late (the bot was off or the bars came in a batch) is
    skipped; an exit is always applied, at the price of its own minute.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

from ..data.holidays import is_short, special
from ..live.yahoo_adapter import five_minute_month
from ..paper.models import ExitReason, TradeStatus
from ..trend import (DAYS, EVERY, FIRST, FLAT, LAST, OPEN, SHORT_FLAT, SHORT_LAST, Day, band,
                     decide)
from .engine import BotRuntime
from .models import CycleResult

log = logging.getLogger(__name__)
NY = "America/New_York"
SLOTS = range(FIRST, FLAT, EVERY)
FRESH = 5                    # minutes: an entry seen later than this is not taken
RETRY = 1800                 # seconds between two requests for missing days


def sessions_before(day, n: int) -> list[str]:
    """The last `n` days the market opened at 9:30 before `day`."""
    out, d = [], pd.Timestamp(day).date()
    while len(out) < n:
        d -= timedelta(days=1)
        s = special(d)
        if d.weekday() < 5 and not (s and s[0] is None):
            out.append(d.isoformat())
    return out[::-1]


def session(bars: pd.DataFrame) -> pd.DataFrame:
    m = bars.index.hour * 60 + bars.index.minute
    return bars[(m >= OPEN) & (m < 960)]


def hhmm(m: int) -> str:
    return f"{m // 60}:{m % 60:02d}"


def naive(x) -> pd.Timestamp:
    """New York's clock, without zone."""
    t = pd.Timestamp(x)
    return t if t.tzinfo is None else t.tz_convert(NY).tz_localize(None)


class Memory:
    """{day: {"close": price, "reach": {"600": 0.004, ...}}} of past days."""

    def __init__(self, path: Path, fetch=five_minute_month):
        self.path, self.fetch, self._asked = Path(path), fetch, None
        try:
            self.days = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.days = {}

    def learn(self, bars: pd.DataFrame, today, wanted: list[str]) -> None:
        """Keep the finished days in `bars` that are still missing."""
        new = False
        rth = session(bars)
        for day, b in rth.groupby(rth.index.normalize()):
            key = str(day.date())
            if day >= pd.Timestamp(today) or key not in wanted or key in self.days:
                continue
            d = Day(b)
            end = SHORT_FLAT if is_short(day) else FLAT
            if d.open is None or d.minute[-1] < end - 6:         # only part of the day
                continue
            self.days[key] = {"close": float(d.close[-1]), "reach": {str(m): d.reach(m) for m in SLOTS}}
            new = True
        if new:
            self.days = dict(sorted(self.days.items())[-60:])
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.days))
                tmp.replace(self.path)
            except OSError:
                pass

    def before(self, today, bars: pd.DataFrame, symbol: str) -> list[dict] | None:
        """The last 14 sessions, or None while any of them is missing."""
        wanted = sessions_before(today, DAYS)
        if any(k not in self.days for k in wanted):
            self.learn(bars, today, wanted)
        if any(k not in self.days for k in wanted) and \
                (self._asked is None or time.monotonic() - self._asked > RETRY):
            self._asked = time.monotonic()
            try:
                self.learn(self.fetch(symbol), today, wanted)
            except ConnectionError as exc:
                log.warning("TENDENCIA: %s", exc)
        have = [self.days.get(k) for k in wanted]
        # yesterday is a must (its close); one other day may be missing from the data
        return [d for d in have if d] if have[-1] and have.count(None) <= 1 else None


class TrendRuntime(BotRuntime):
    fetch = staticmethod(five_minute_month)
    _memory: Memory | None = None
    stop_pct: float | None = None         # Set up 30: fixed stop, % of the entry

    def run_cycle(self, symbol: str, tf_bars: dict | None = None) -> CycleResult:
        now = self.last_run_at = self.now_fn()
        one = (tf_bars or {}).get("1m")
        if symbol != "NQ" or one is None or one.empty:
            return CycleResult(ran=False, timestamp=now, reason="no data available")
        # the engine labels a bar by its close; trend.py by the minute it opens
        bars = one[["open", "high", "low", "close", "volume"]]
        t = bars.index if bars.index.tz is None else bars.index.tz_convert(NY).tz_localize(None)
        bars = bars.set_axis(t - pd.Timedelta(minutes=1))
        zone = one.index.tz
        if self._memory is None:
            self._memory = Memory(Path(self.signal_log_path).parent / "days.json", self.fetch)
        last = bars.index[-1]
        for trade in self.paper_tracker.active(symbol):
            self._follow(trade, bars, zone)
        minute = last.hour * 60 + last.minute + 1                 # what the clock says when it closes
        if last.weekday() < 5 and OPEN < minute <= 960:
            past = self._memory.before(last.normalize(), bars, symbol)
            slot = (minute - FIRST) // EVERY * EVERY + FIRST
            if past is None:
                self._say(symbol, one.index[-1], "todavía le faltan datos de los últimos 14 días")
            elif minute >= FIRST and slot in SLOTS and minute - slot <= FRESH:
                self._decide(symbol, bars, last.normalize(), slot, past, one.index[-1])
        return CycleResult(ran=True, timestamp=now)

    # ------------------------------------------------------------------ #
    def _rule(self, bars, day, slot: int, past, side: int):
        """(want, price, vwap, top, bottom) at `slot`, or None without data."""
        today = session(bars[bars.index.normalize() == day])
        if today.empty:
            return None
        d = Day(today)
        at = d.at(slot)
        i = int(np.searchsorted(d.minute, slot)) - 1
        if d.open is None or at is None or slot - d.minute[i] > FRESH:
            return None
        reach = float(np.mean([p["reach"][str(slot)] for p in past]))
        top, bottom = band(d.open, past[-1]["close"], reach)
        return decide(side, *at, top, bottom), *at, top, bottom

    def _follow(self, trade, bars, zone) -> None:
        """Every new minute of an open trade, in order, until its exit."""
        tr = self.paper_tracker
        day = naive(trade.opened_at).normalize()
        since = naive(trade.last_bar_time or trade.opened_at)                 # that bar closed then
        flat = SHORT_FLAT if is_short(day) else FLAT
        side = 1 if trade.is_long else -1
        new = bars[bars.index >= since]
        closed = None
        for opens, b in new.iterrows():
            if opens.normalize() != day:                          # it never saw the end of that day
                tr._close_unwatched(trade)
                break
            ends = opens + pd.Timedelta(minutes=1)
            stamp = ends if zone is None else ends.tz_localize(NY).tz_convert(zone)
            price, minute = float(b["close"]), opens.hour * 60 + opens.minute + 1
            up, down = float(b["high"]) - trade.entry, trade.entry - float(b["low"])
            trade.mfe_points = max(trade.mfe_points, up if side > 0 else down)
            trade.mae_points = min(trade.mae_points, -down if side > 0 else -up)
            trade.current_price, trade.pnl_points = price, trade.points_at(price)
            trade.r_multiple = trade.pnl_points / trade.initial_risk
            trade.last_bar_time = trade.updated_at = stamp
            trade.bars_held += 1
            if not (trade.context or {}).get("no_stop") and side * ((float(b["low"]) if side > 0 else float(b["high"])) - trade.stop) <= 0:
                jump = float(b["open"])                          # it opened past the stop: filled there
                closed = (stamp, min(trade.stop, jump) if side > 0 else max(trade.stop, jump),
                          ExitReason.STOP, TradeStatus.STOPPED)
            elif minute >= flat:
                closed = (stamp, price, ExitReason.EOD, TradeStatus.CLOSED)
            elif minute in SLOTS:
                past = self._memory.before(day, bars, trade.instrument)
                r = self._rule(bars[bars.index <= opens], day, minute, past, side) if past else None
                if r and r[0] != side:
                    closed = (stamp, price, ExitReason.INVALIDATION, TradeStatus.INVALIDATED)
            if closed:
                tr._close(trade, *closed, market=True)
                break
        tr._reconcile()
        if trade.is_open:
            tr._save_open()

    def _decide(self, symbol, bars, day, slot: int, past, stamp) -> None:
        tr = self.paper_tracker
        if tr.has_open(symbol):
            return
        last, flat = (SHORT_LAST, SHORT_FLAT) if is_short(day) else (LAST, FLAT)
        if slot > last:
            return self._say(symbol, stamp, "ya pasó su última hora de entrada")
        # its stop took it out after this look: the next one is in 30 minutes
        looked = day + pd.Timedelta(minutes=slot)
        if any(naive(t.closed_at) > looked for t in tr.closed_trades[-3:]
               if t.instrument == symbol and t.closed_at is not None):
            return
        r = self._rule(bars, day, slot, past, 0)
        if r is None:
            return self._say(symbol, stamp, f"faltan velas de las {hhmm(slot)}")
        want, price, vwap, top, bottom = r
        if not want:
            return self._say(symbol, stamp, f"a las {hhmm(slot)} el precio seguía dentro de lo normal"
                             if bottom <= price <= top else f"a las {hhmm(slot)} el VWAP no lo acompañaba")
        line = max(top, vwap) if want > 0 else min(bottom, vwap)
        side = "LONG" if want > 0 else "SHORT"
        price_in = float(bars["close"].iloc[-1])
        stop = None if self.stop_pct is None else price_in * (1 - want * self.stop_pct / 100)
        trade = tr.open_trade(
            signal_id=f"tendencia-{symbol}-{day.date()}-{slot}", instrument=symbol, direction=side,
            setup="tendencia", entry=price_in, stop=round(line * 4) / 4 if stop is None else stop,
            take_profits=[], opened_at=stamp, timeframe="1m",
            context={**({"no_stop": True} if stop is None else {}), "session": "RTH",
                     "trend": {"at": hhmm(slot), "line": round(line * 4) / 4, "vwap": round(vwap, 2),
                               "top": round(top, 2), "bottom": round(bottom, 2), "flat": hhmm(flat)}})
        if trade is not None:
            self._say(symbol, stamp, None, side)

    def _say(self, symbol, stamp, why: str | None, action: str = "NO_TRADE") -> None:
        """What the Bots tab shows as its last look."""
        self.ghost_last_decision = {**(self.ghost_last_decision or {}), symbol: {
            "timestamp": pd.Timestamp(stamp).isoformat(), "action": action,
            "no_trade_reasons": [why] if why else []}}
