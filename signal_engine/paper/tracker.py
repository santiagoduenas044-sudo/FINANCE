"""PaperTradeTracker (Phase 14) — GHOST's trade memory.

Creates simulated trades from GHOST's decisions, updates them on every newly
CLOSED bar (P&L, R, MFE/MAE, TP/SL/invalidation), prevents duplicate trades,
persists open + closed trades to disk (restart recovery), and computes simple
aggregate statistics.

NO broker, NO order execution, NO real money — purely internal bookkeeping over
delayed/historical bars. No-lookahead is the caller's responsibility: only feed
`update_on_bar` bars that have already closed at or after the trade's opening
bar; the tracker never peeks at future data.

Intrabar ambiguity: when a single OHLC bar's range contains BOTH a protective
level (stop/invalidation) and a take-profit, the true intrabar order is unknown
from OHLC alone. We resolve it CONSERVATIVELY — the protective level wins — so a
win is never over-reported (same convention as setups.models.update_status).
This is a deliberate, documented assumption, not fabricated data.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

import pandas as pd

from .models import ExitReason, PaperTrade, TradeStatus


def whole_contract_partial(fraction: float, contracts: int) -> float:
    """The TP1 partial as whole contracts, since half of 5 MNQ cannot be
    closed: 50% of 5 -> 3 closed, 2 left (half rounds up; always at least
    one closed and one left). One contract keeps the plain fraction."""
    n = int(contracts or 1)
    if n <= 1 or fraction <= 0 or fraction >= 1:
        return fraction
    k = min(n - 1, max(1, math.floor(n * fraction + 0.5)))
    return k / n


# A trade nobody watched: the bot (or its set up) was off for longer than this
# and a new trading day began. It is closed where the bot last saw it.
UNWATCHED = pd.Timedelta(hours=2)
# A closed trade that lasted this long crossed days the bot never watched
# (every strategy is flat at 16:55): its result is not real.
VOID_AFTER = pd.Timedelta(hours=24)
# Bars missing for longer than this (power cut, no internet, Mac asleep): the
# stop order would have been sitting at the broker, so it fills at its level,
# never at a far-away open seen when the bot came back.
DATA_GAP = pd.Timedelta(minutes=15)
# A loss bigger than this many stops cannot happen with a stop in place; such a
# record comes from a bot that was not watching and leaves the record.
VOID_LOSS_R = -3.0


def _trading_day(ts) -> str:
    """CME trading day (naive = ET): 18:00 ET opens the next date."""
    t = pd.Timestamp(ts)
    t = t.tz_localize("America/New_York") if t.tzinfo is None else t.tz_convert("America/New_York")
    return (t + pd.Timedelta(hours=6)).date().isoformat()


def unwatched(trade: PaperTrade, bar_time) -> bool:
    """The bot stopped watching `trade` and comes back on another trading day."""
    last = trade.last_bar_time if trade.last_bar_time is not None else trade.opened_at
    try:
        gap = pd.Timestamp(bar_time) - pd.Timestamp(last)
    except (TypeError, ValueError):
        return False
    return gap > UNWATCHED and _trading_day(bar_time) != _trading_day(last)


class PaperTradeTracker:
    def __init__(self, store_dir: str | Path | None = None,
                 breakeven_after_tp1: bool = False, partial_at_tp1: float = 0.0,
                 be_trigger_r: float | None = None, be_offset_points: float = 0.0,
                 trail_start_r: float | None = None, trail_distance_r: float = 1.0,
                 be_at_progress: float | None = None,
                 lock_steps: list | None = None,
                 slippage_points: float = 0.0, gap_fills: bool = False,
                 time_exit_minutes: int | None = None, time_exit_progress: float = 0.33,
                 partial_at_progress: float | None = None):
        # Once TP1 is reached the trade continues toward TP2 with its ORIGINAL
        # stop, so a winner can hand back the whole move and close at -1R. Move
        # the stop to entry instead and that giveback becomes ~0R. Measured on
        # the ES sample through this tracker: expectancy 0.500R -> 0.583R,
        # profit factor 2.00 -> 3.33, net 10.0R -> 14.0R at the same 2.0R
        # drawdown. Win rate FALLS (50% -> 42%) because breakeven exits count as
        # non-wins — which is why win rate is the wrong thing to steer by.
        self.breakeven_after_tp1 = breakeven_after_tp1
        # Close this fraction of the position at TP1 ("take partials") and let
        # the rest run to TP2. 0 = all-or-nothing, the previous behaviour.
        self.partial_at_tp1 = min(max(partial_at_tp1, 0.0), 1.0)
        # Stop management, applied after each bar for the NEXT bar (a level
        # moved on this bar can never close it retroactively). The stop only
        # ever tightens. None disables each rule.
        #   be_trigger_r: once the trade has run this many R in its favour,
        #     stop to entry (+ be_offset_points, e.g. to cover costs).
        #   trail_start_r / trail_distance_r: once it has run trail_start_r R,
        #     the stop follows the best price at trail_distance_r R behind.
        #   be_at_progress: once price has covered this fraction of the way
        #     to the final target, stop to entry (+ be_offset_points).
        #   lock_steps: [(reached, locked), ...] fractions of the way to the
        #     final target: once price has covered `reached`, the stop goes
        #     to entry + `locked` of the way (+ be_offset_points).
        self.be_trigger_r = be_trigger_r
        self.be_offset_points = be_offset_points
        self.be_at_progress = be_at_progress
        self.lock_steps = sorted((float(a), float(b)) for a, b in (lock_steps or []))
        self.trail_start_r = trail_start_r
        self.trail_distance_r = trail_distance_r
        # Costs of a real fill. slippage_points: a market order (an entry
        # "now", a stop, an invalidation or the end-of-day flat) fills this
        # much worse; a target is a resting limit and fills at its price.
        # gap_fills: a bar that OPENS past the stop fills at that open, not at
        # the stop (the price jumped over it). Both off = the old exact fills.
        self.slippage_points = max(float(slippage_points or 0.0), 0.0)
        # A first exit at this fraction of the way to the target (0.5 =
        # halfway): partial_at_tp1 closes there, the rest goes on to the
        # target with its stop at entry + be_offset_points.
        self.partial_at_progress = partial_at_progress
        self.gap_fills = bool(gap_fills)
        # salida por tiempo: close a trade that has not moved after N minutes
        self.time_exit_minutes = time_exit_minutes
        self.time_exit_progress = float(time_exit_progress)
        self.open_trades: list[PaperTrade] = []
        self.closed_trades: list[PaperTrade] = []
        # Phase 15: dedup by signal_id (guards restart + polling reprocesses)
        # and remember all signal_ids we have ever processed (approved or not).
        self._processed_signal_ids: set[str] = set()
        self._store_dir = Path(store_dir) if store_dir else None
        if self._store_dir is not None:
            self._load()

    @classmethod
    def from_config(cls, gcfg, store_dir: str | Path | None = None) -> "PaperTradeTracker":
        """The tracker exactly as the live bot runs it for a GhostConfig."""
        return cls(store_dir=store_dir, breakeven_after_tp1=gcfg.breakeven_after_tp1,
                   partial_at_tp1=whole_contract_partial(gcfg.partial_at_tp1, gcfg.contracts),
                   be_trigger_r=gcfg.be_trigger_r,
                   be_offset_points=gcfg.be_offset_points, trail_start_r=gcfg.trail_start_r,
                   trail_distance_r=gcfg.trail_distance_r, be_at_progress=gcfg.be_at_progress,
                   lock_steps=gcfg.lock_steps,
                   slippage_points=getattr(gcfg, "slippage_points", 0.0),
                   gap_fills=getattr(gcfg, "gap_fills", False),
                   partial_at_progress=getattr(gcfg, "partial_at_progress", None),
                   time_exit_minutes=getattr(gcfg, "time_exit_minutes", None),
                   time_exit_progress=getattr(gcfg, "time_exit_progress", 0.33))

    # ------------------------------------------------------------------ #
    # Creation + duplicate protection
    # ------------------------------------------------------------------ #
    def has_open(self, instrument: str, direction: str | None = None,
                 setup: str | None = None) -> bool:
        """Phase 15: max_open_per_symbol=1 semantics — an open trade for the
        symbol (any direction/setup) blocks new ones. The direction/setup
        parameters are kept for backward compatibility with existing callers
        but are ignored: one open trade per instrument is the invariant."""
        return any(t.instrument == instrument and t.is_open for t in self.open_trades)

    def last_closed(self, instrument: str) -> PaperTrade | None:
        """Most recently closed trade for the symbol (any reason). Used for
        cooldown gating."""
        recent = [t for t in self.closed_trades if t.instrument == instrument
                  and t.closed_at is not None]
        return max(recent, key=lambda t: t.closed_at) if recent else None

    def is_in_cooldown(self, instrument: str, now: pd.Timestamp,
                       cooldown_bars: int, bar_seconds: float,
                       trigger_reasons: list[str]) -> tuple[bool, dict]:
        """Deterministic cooldown check. Returns (in_cooldown, info) with the
        previous trade id, its closed_at, cooldown_until, bars remaining. Never
        raises — returns (False, {}) when disabled or no history exists."""
        if cooldown_bars <= 0 or bar_seconds <= 0:
            return False, {}
        last = self.last_closed(instrument)
        if last is None or last.exit_reason is None:
            return False, {}
        if last.exit_reason.value.upper() not in {r.upper() for r in trigger_reasons}:
            return False, {}
        window = cooldown_bars * bar_seconds
        elapsed = (now - last.closed_at).total_seconds()
        if elapsed >= window:
            return False, {}
        remaining = window - elapsed
        return True, {
            "previous_trade_id": last.signal_id,
            "closed_at": last.closed_at.isoformat(),
            "cooldown_until": (last.closed_at + pd.Timedelta(seconds=window)).isoformat(),
            "bars_remaining": round(remaining / bar_seconds, 2),
        }

    def has_processed(self, signal_id: str) -> bool:
        """Phase 15: has this exact signal_id already been evaluated (approved
        or rejected) since we started? Survives restart via _load()."""
        return signal_id in self._processed_signal_ids

    def mark_processed(self, signal_id: str) -> None:
        self._processed_signal_ids.add(signal_id)

    def open_trade(self, *, signal_id: str, instrument: str, direction: str,
                   setup: str, entry: float, stop: float, take_profits: list[float],
                   opened_at: pd.Timestamp, invalidation_price: float = 0.0,
                   timeframe: str | None = None, context: dict | None = None,
                   fill: str = "immediate") -> PaperTrade | None:
        """Create a PaperTrade. Returns None if the symbol already has an open
        trade or if this exact signal_id was already processed (restart-safe
        duplicate guard)."""
        if self.has_processed(signal_id):
            return None
        if self.has_open(instrument):
            return None
        if fill == "immediate" and self.slippage_points:
            # a market entry: filled a little worse than the price that triggered it
            context = {**(context or {}), "signal_entry": entry}
            entry = entry + self.slippage_points if direction == "LONG" else entry - self.slippage_points
        if self.partial_at_progress and len(take_profits or []) == 1 and self.partial_at_tp1 > 0:
            # one target only: a plan that already has its own TP1 keeps it
            final = take_profits[-1]
            first = entry + self.partial_at_progress * (final - entry)
            take_profits = [round(first * 4) / 4, final]          # on the 0.25 tick
        risk = abs(entry - stop)
        trade = PaperTrade(
            signal_id=signal_id, instrument=instrument, direction=direction,
            setup=setup, entry=entry, stop=stop, take_profits=list(take_profits),
            opened_at=opened_at, initial_risk=risk if risk > 0 else 1e-9,
            invalidation_price=invalidation_price, timeframe=timeframe,
            context=context or {},
        )
        # "immediate": filled at entry at the decision close (entry == close[N],
        # known with no lookahead). "limit": wait for a later bar to touch entry.
        trade.status = TradeStatus.ACTIVE if fill == "immediate" else TradeStatus.PENDING
        trade.updated_at = opened_at
        trade.last_bar_time = opened_at
        self.open_trades.append(trade)
        self.mark_processed(signal_id)
        self._save_open()
        return trade

    # ------------------------------------------------------------------ #
    # Per-bar update
    # ------------------------------------------------------------------ #
    def update_symbol(self, instrument: str, bar: pd.Series,
                      bar_time: pd.Timestamp) -> list[PaperTrade]:
        """Update every open trade for `instrument` with one closed bar. Returns
        the trades that closed on this bar."""
        just_closed: list[PaperTrade] = []
        for trade in list(self.open_trades):
            if trade.instrument != instrument or not trade.is_open:
                continue
            if trade.last_bar_time is not None and bar_time <= trade.last_bar_time:
                continue  # never process a bar at/at-before what we already saw
            if unwatched(trade, bar_time):
                self._close_unwatched(trade)
            else:
                self.update_on_bar(trade, bar, bar_time)
                if trade.is_open:
                    self._maybe_time_exit(trade, bar, bar_time)
            if not trade.is_open:
                just_closed.append(trade)
        self._reconcile()
        return just_closed

    def update_on_bar(self, trade: PaperTrade, bar: pd.Series,
                      bar_time: pd.Timestamp) -> None:
        high = float(bar["high"]); low = float(bar["low"]); close = float(bar["close"])
        opn = float(bar["open"]) if "open" in bar and bar["open"] == bar["open"] else None
        prev = trade.last_bar_time if trade.last_bar_time is not None else trade.opened_at
        try:
            if pd.Timestamp(bar_time) - pd.Timestamp(prev) > DATA_GAP:
                opn = None                  # missed bars: no "jump" fill, the level
        except (TypeError, ValueError):
            pass
        trade.last_bar_time = bar_time
        trade.updated_at = bar_time
        trade.bars_held += 1

        long = trade.is_long

        # --- fill a PENDING limit entry (or cancel if invalidated first) ---- #
        if trade.status is TradeStatus.PENDING:
            inval = trade.invalidation_price
            invalidated = inval and ((low <= inval) if long else (high >= inval))
            touched = (low <= trade.entry <= high)
            if invalidated and not touched:
                self._close(trade, bar_time, inval, ExitReason.CANCELLED,
                            TradeStatus.CANCELLED)
                return
            if touched:
                trade.status = TradeStatus.ACTIVE
            else:
                return  # still waiting to fill

        # --- excursions / P&L (points + R) ---------------------------------- #
        favorable = (high - trade.entry) if long else (trade.entry - low)
        adverse = (low - trade.entry) if long else (trade.entry - high)
        trade.mfe_points = max(trade.mfe_points, favorable)
        trade.mae_points = min(trade.mae_points, adverse)
        trade.mfe_r = trade.mfe_points / trade.initial_risk
        trade.mae_r = trade.mae_points / trade.initial_risk
        trade.current_price = close
        trade.pnl_points = trade.points_at(close)
        trade.r_multiple = trade.pnl_points / trade.initial_risk

        # --- exits, in a deterministic, conservative order ------------------ #
        stop, inval = trade.stop, trade.invalidation_price
        tp1, tp2 = trade.tp1, trade.tp2

        stop_hit = (low <= stop) if long else (high >= stop)
        inval_distinct = inval and inval != stop
        inval_hit = inval_distinct and ((low <= inval) if long else (high >= inval))
        # which protective level is reached FIRST as price moves against us?
        # LONG: the HIGHER level (closer to entry) is hit first as price falls.
        if stop_hit or inval_hit:
            if inval_hit and (not stop_hit or _closer_to_entry(trade, inval, stop)):
                self._close(trade, bar_time, self._gap(trade, inval, opn), ExitReason.INVALIDATION,
                            TradeStatus.INVALIDATED, market=True)
            else:
                self._close(trade, bar_time, self._gap(trade, stop, opn), ExitReason.STOP,
                            TradeStatus.STOPPED, market=True)
            return

        # Targets (protective already ruled out this bar).
        if tp2 is not None and ((high >= tp2) if long else (low <= tp2)):
            trade.tp1_hit = True
            trade.partial_fraction = self.partial_at_tp1
            self._close(trade, bar_time, tp2, ExitReason.TP2, TradeStatus.TP2_HIT)
            return
        if tp1 is not None and ((high >= tp1) if long else (low <= tp1)):
            trade.tp1_hit = True
            if tp2 is None:
                self._close(trade, bar_time, tp1, ExitReason.TP1, TradeStatus.TP1_HIT)
            else:
                trade.status = TradeStatus.TP1_HIT   # partial; still open toward TP2
                trade.partial_fraction = self.partial_at_tp1
                trade.pnl_points = trade.points_at(close)
                trade.r_multiple = trade.pnl_points / trade.initial_risk
                if self.breakeven_after_tp1:
                    # Takes effect from the NEXT bar: this bar's protective
                    # levels were already evaluated above, so the move can
                    # never retroactively close a trade that was still alive.
                    # Never loosens a stop a trailing rule already tightened.
                    off = self.be_offset_points if self.partial_at_progress else 0.0
                    be = trade.entry + off if trade.is_long else trade.entry - off
                    trade.stop = self._tighter(trade, trade.stop, be)
                # for the exit message: when it secured the partial, and the new stop
                trade.context = {**(trade.context or {}), "tp1_at": pd.Timestamp(bar_time).isoformat(),
                                 "tp1_stop": trade.stop}
        self._manage_stop(trade)
        self._save_open()

    @staticmethod
    def _tighter(trade: PaperTrade, current: float, proposed: float) -> float:
        return max(current, proposed) if trade.is_long else min(current, proposed)

    def _manage_stop(self, trade: PaperTrade) -> None:
        """Breakeven and trailing rules (see __init__). Uses the best price
        reached so far, including this bar; effective from the next bar."""
        long = trade.is_long
        new = trade.stop
        off = self.be_offset_points
        if self.be_trigger_r is not None and trade.mfe_r >= self.be_trigger_r:
            new = self._tighter(trade, new, trade.entry + off if long else trade.entry - off)
        final = trade.tp2 if trade.tp2 is not None else trade.tp1
        if self.be_at_progress is not None and final is not None:
            dist = abs(final - trade.entry)
            if dist > 0 and trade.mfe_points >= self.be_at_progress * dist:
                new = self._tighter(trade, new, trade.entry + off if long else trade.entry - off)
        if self.lock_steps and final is not None:
            dist = abs(final - trade.entry)
            for reached, locked in self.lock_steps:
                if dist > 0 and trade.mfe_points >= reached * dist:
                    gain = locked * dist + off
                    new = self._tighter(trade, new,
                                        trade.entry + gain if long else trade.entry - gain)
        if self.trail_start_r is not None and trade.mfe_r >= self.trail_start_r:
            gap = self.trail_distance_r * trade.initial_risk
            best = trade.entry + trade.mfe_points if long else trade.entry - trade.mfe_points
            new = self._tighter(trade, new, best - gap if long else best + gap)
        trade.stop = new

    def invalidate_symbol(self, instrument: str, price: float,
                          bar_time: pd.Timestamp, reason: str = "structure") -> list[PaperTrade]:
        """Externally invalidate open trades for a symbol (e.g. GHOST's structure
        layer says the thesis broke before TP/SL). Closes them as INVALIDATED."""
        closed = []
        for trade in list(self.open_trades):
            if trade.instrument == instrument and trade.is_open:
                trade.context = {**trade.context, "invalidation_note": reason}
                self._close(trade, bar_time, price, ExitReason.INVALIDATION,
                            TradeStatus.INVALIDATED, market=True)
                closed.append(trade)
        self._reconcile()
        return closed

    def close_symbol_eod(self, instrument: str, price: float,
                         bar_time: pd.Timestamp) -> list[PaperTrade]:
        """Force-flatten open trades for a symbol at the regular-session close.
        Called once the bar's session is no longer RTH: neither win nor loss by
        the strategy's own targets, just the operator's rule that nothing rides
        into the overnight session. `price` is the real close of that bar, so
        this is not a fabricated fill."""
        closed = []
        for trade in list(self.open_trades):
            if trade.instrument == instrument and trade.is_open:
                if unwatched(trade, bar_time):
                    self._close_unwatched(trade)
                else:
                    self._close(trade, bar_time, price, ExitReason.EOD, TradeStatus.CLOSED,
                                market=True)
                closed.append(trade)
        self._reconcile()
        return closed

    def _maybe_time_exit(self, trade: PaperTrade, bar, bar_time) -> None:
        """Salida por tiempo: after time_exit_minutes, a trade that never went
        time_exit_progress of the way to its target (and secured nothing yet)
        is closed at this bar's close."""
        if not self.time_exit_minutes or trade.tp1_hit or not trade.take_profits:
            return
        try:
            held = pd.Timestamp(bar_time) - pd.Timestamp(trade.opened_at)
        except (TypeError, ValueError):
            return
        if held < pd.Timedelta(minutes=self.time_exit_minutes):
            return
        way = abs(trade.take_profits[-1] - trade.entry)
        if way > 0 and trade.mfe_points < self.time_exit_progress * way:
            trade.context = {**trade.context, "close_note": f"no avanzó en "
                             f"{self.time_exit_minutes} min: cerrado por tiempo"}
            self._close(trade, bar_time, float(bar["close"]), ExitReason.EXPIRED,
                        TradeStatus.CLOSED, market=True)

    def _close_unwatched(self, trade: PaperTrade) -> None:
        """Closed at the last price the bot saw, when it saw it (the bot or the
        set up was off): never at a price days later. Same rule as ORBIT."""
        when = trade.last_bar_time if trade.last_bar_time is not None else trade.opened_at
        trade.context = {**trade.context, "close_note": "el bot no estaba mirando: "
                         "cerrado al último precio que vio"}
        self._close(trade, when, trade.current_price, ExitReason.EOD, TradeStatus.CLOSED,
                    market=True)

    # ------------------------------------------------------------------ #
    def _gap(self, trade: PaperTrade, level: float, opn: float | None) -> float:
        """Where a protective order really fills: at the level, or at the
        bar's open when the price jumped past it (gap_fills)."""
        if not self.gap_fills or opn is None:
            return level
        return min(level, opn) if trade.is_long else max(level, opn)

    def _close(self, trade: PaperTrade, when: pd.Timestamp, price: float,
               reason: ExitReason, status: TradeStatus, market: bool = False) -> None:
        if market and self.slippage_points:
            price = price - self.slippage_points if trade.is_long else price + self.slippage_points
        trade.status = status
        trade.exit_price = price
        trade.exit_reason = reason
        trade.closed_at = when
        trade.current_price = price
        trade.pnl_points = trade.points_at(price)
        trade.r_multiple = trade.pnl_points / trade.initial_risk
        # keep MFE/MAE consistent with the realized exit
        trade.mfe_points = max(trade.mfe_points, trade.pnl_points)
        trade.mae_points = min(trade.mae_points, trade.pnl_points)
        trade.mfe_r = trade.mfe_points / trade.initial_risk
        trade.mae_r = trade.mae_points / trade.initial_risk
        try:
            trade.duration_seconds = float((trade.closed_at - trade.opened_at).total_seconds())
        except Exception:  # noqa: BLE001
            trade.duration_seconds = None
        self._record_closed(trade)

    def _reconcile(self) -> None:
        still_open = [t for t in self.open_trades if t.is_open]
        if len(still_open) != len(self.open_trades):
            self.open_trades = still_open
            self._save_open()

    # ------------------------------------------------------------------ #
    # Views / stats
    # ------------------------------------------------------------------ #
    def active(self, instrument: str | None = None) -> list[PaperTrade]:
        return [t for t in self.open_trades
                if t.is_open and (instrument is None or t.instrument == instrument)]

    def history(self, limit: int | None = None) -> list[PaperTrade]:
        out = list(self.closed_trades)[::-1]
        return out[:limit] if limit else out

    def stats(self) -> dict:
        return compute_stats(self.closed_trades)

    # ------------------------------------------------------------------ #
    # Persistence (open snapshot + append-only closed log)
    # ------------------------------------------------------------------ #
    def _open_path(self) -> Path:
        return self._store_dir / "paper_open.json"

    def _closed_path(self) -> Path:
        return self._store_dir / "paper_closed.jsonl"

    def _save_open(self) -> None:
        if self._store_dir is None:
            return
        try:
            self._store_dir.mkdir(parents=True, exist_ok=True)
            data = [t.to_dict() for t in self.open_trades if t.is_open]
            self._open_path().write_text(json.dumps(data))
        except OSError:
            pass  # best-effort; persistence failure never breaks tracking

    def _record_closed(self, trade: PaperTrade) -> None:
        self.closed_trades.append(trade)
        if self._store_dir is None:
            return
        try:
            self._store_dir.mkdir(parents=True, exist_ok=True)
            with open(self._closed_path(), "a") as fh:
                fh.write(json.dumps(trade.to_dict()) + "\n")
        except OSError:
            pass

    def _load(self) -> None:
        op = self._open_path()
        if op.exists():
            try:
                self.open_trades = [PaperTrade.from_dict(d) for d in json.loads(op.read_text())]
            except (OSError, ValueError):
                self.open_trades = []
        cp = self._closed_path()
        if cp.exists():
            try:
                self.closed_trades = [PaperTrade.from_dict(json.loads(line))
                                      for line in cp.read_text().splitlines() if line.strip()]
            except (OSError, ValueError):
                self.closed_trades = []
        self._void_unwatched_closes()
        # Phase 15: restart-safe duplicate guard — remember every signal_id we
        # ever accepted (whether the trade is still open or already closed).
        for t in list(self.open_trades) + list(self.closed_trades):
            self._processed_signal_ids.add(t.signal_id)

    def _void_unwatched_closes(self) -> None:
        """Trades already recorded whose result is not real: closed days after
        they opened, or lost more than 3 stops (a fill seen after a power cut
        or a sleeping Mac, before the rules above). They leave the record and go to paper_voided.jsonl,
        with a copy of the record as it was."""
        bad = []
        for t in self.closed_trades:
            try:
                if t.closed_at is not None and \
                        pd.Timestamp(t.closed_at) - pd.Timestamp(t.opened_at) > VOID_AFTER and \
                        _trading_day(t.closed_at) != _trading_day(t.opened_at):
                    bad.append(t)
                elif t.r_multiple < VOID_LOSS_R and not (t.context or {}).get("no_stop"):
                    bad.append(t)
            except (TypeError, ValueError):
                continue
        if not bad or self._store_dir is None:
            return
        cp = self._closed_path()
        try:
            stamp = pd.Timestamp.now(tz="America/New_York").strftime("%Y%m%d-%H%M%S")
            cp.with_name(f"paper_closed.before-void-{stamp}.jsonl").write_text(cp.read_text())
            with open(self._store_dir / "paper_voided.jsonl", "a") as fh:
                for t in bad:
                    why = ("perdió más de 3 veces su stop: el bot no estaba viendo el mercado"
                           if t.r_multiple < VOID_LOSS_R else
                           "cerró días después de abrir, sin que el bot mirara")
                    fh.write(json.dumps({**t.to_dict(), "void_reason": why}) + "\n")
            ids = {id(t) for t in bad}
            self.closed_trades = [t for t in self.closed_trades if id(t) not in ids]
            tmp = cp.with_suffix(".tmp")
            tmp.write_text("".join(json.dumps(t.to_dict()) + "\n" for t in self.closed_trades))
            tmp.replace(cp)
        except OSError:
            pass


def _closer_to_entry(trade: PaperTrade, a: float, b: float) -> bool:
    """Is level `a` reached before level `b` as price moves against the trade?
    LONG: both are below entry, the HIGHER one is hit first. SHORT: mirror."""
    return (a > b) if trade.is_long else (a < b)


def compute_stats(trades: list[PaperTrade]) -> dict:
    """Aggregate closed-trade statistics. Expectancy here is simply the average
    R per trade — NOT a probability of winning."""
    closed = [t for t in trades if not t.is_open]
    n = len(closed)
    base = {
        "total_trades": n, "wins": 0, "losses": 0, "breakeven": 0,
        "win_rate": 0.0, "avg_r": 0.0, "total_r": 0.0, "expectancy_r": 0.0,
        "avg_mfe_r": 0.0, "avg_mae_r": 0.0, "avg_duration_seconds": 0.0,
        "by_setup": {}, "by_session": {}, "by_regime": {}, "by_direction": {},
    }
    if n == 0:
        return base
    rs = [t.r_multiple for t in closed]
    wins = [t for t in closed if t.r_multiple > 0]
    losses = [t for t in closed if t.r_multiple < 0]
    be = [t for t in closed if t.r_multiple == 0]
    durs = [t.duration_seconds for t in closed if t.duration_seconds is not None]
    base.update(
        wins=len(wins), losses=len(losses), breakeven=len(be),
        win_rate=round(len(wins) / n, 4),
        avg_r=round(sum(rs) / n, 4), total_r=round(sum(rs), 4),
        expectancy_r=round(sum(rs) / n, 4),
        avg_mfe_r=round(sum(t.mfe_r for t in closed) / n, 4),
        avg_mae_r=round(sum(t.mae_r for t in closed) / n, 4),
        avg_duration_seconds=round(sum(durs) / len(durs), 1) if durs else 0.0,
        by_setup=_group(closed, lambda t: t.setup),
        by_session=_group(closed, lambda t: t.context.get("session", "?")),
        by_regime=_group(closed, lambda t: t.context.get("regime", "?")),
        by_direction=_group(closed, lambda t: t.direction),
    )
    return base


def _group(trades: list[PaperTrade], keyfn) -> dict:
    out: dict[str, dict] = {}
    for t in trades:
        k = str(keyfn(t))
        g = out.setdefault(k, {"trades": 0, "total_r": 0.0, "wins": 0})
        g["trades"] += 1
        g["total_r"] = round(g["total_r"] + t.r_multiple, 4)
        if t.r_multiple > 0:
            g["wins"] += 1
    return out
