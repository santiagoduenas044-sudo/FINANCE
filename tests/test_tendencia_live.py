"""Set up 29 live (runtime/tendencia.py): minute by minute, the backtest's trades."""
import json

import pandas as pd
import pytest

from signal_engine import trend
from signal_engine.api.backtest import BacktestManager
from signal_engine.data.contracts import ContractRegistry
from signal_engine.output import trade_text as tt
from signal_engine.paper.tracker import PaperTradeTracker
from signal_engine.runtime import tendencia as live
from signal_engine.runtime.shadows import alert_note, build_ghost_shadow, load_specs, run_ghost_shadows
from tests.test_trend import _market

SPEC = next(s for s in load_specs("ghost") if s.setup == 29)
ONE = pd.Timedelta(minutes=1)


def _real_days(n, seed):
    """Synthetic prices on days the market really opens."""
    df = _market(days=n + 12, seed=seed, start="2024-10-07")
    days = [d for d in df.index.normalize().unique()
            if live.sessions_before(d + pd.Timedelta(days=1), 1)[0] == str(d.date())][:n]
    return df[df.index.normalize().isin(days)]


def _five(df):
    return df.resample("5min").agg({"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}).dropna()


def _bot(tmp_path, df, clock, SPEC=SPEC):
    """The set up as the live bot builds it, with Yahoo's month replaced by df."""
    rt = build_ghost_shadow(SPEC, ContractRegistry.load(), base=tmp_path)
    assert isinstance(rt, live.TrendRuntime)
    rt.fetch = lambda sym: _five(df[df.index < clock["now"]])
    return rt


def _feed(rt, df, stop, heard, clock, step=1, SPEC=SPEC):
    ends = (df.index + ONE).tz_localize("America/New_York")
    n = int(df.index.searchsorted(stop))
    i = n
    while i < len(df):
        i = min(i + step, len(df))
        clock["now"] = df.index[i - 1]
        a = max(0, i - 530 * 5)                                   # the live bars go back 5 days
        bars = df.iloc[a:i].set_axis(ends[a:i])
        run_ghost_shadows([(SPEC, rt)], "NQ", {"1m": bars}, bars.index[-1], bars.index[-1],
                          notify=lambda s, r, kind, t: heard.append((kind, t.signal_id)))
        if step == 1 and i >= len(df):
            break


@pytest.mark.parametrize("seed", [1, 5])
def test_live_makes_the_backtests_trades(tmp_path, seed):
    df = _real_days(40, seed)                                     # Thanksgiving's short days included
    start = df.index.normalize().unique()[30]
    want = [t for t in trend.simulate(df) if t.opened >= start]
    clock, heard = {"now": start}, []
    rt = _bot(tmp_path, df, clock)
    _feed(rt, df, start, heard, clock)
    got = rt.paper_tracker.closed_trades
    assert len(got) == len(want) > 5 and any(t.why == "vuelve" for t in want)
    for g, w in zip(got, want):
        assert (g.opened_at.tz_localize(None), g.closed_at.tz_localize(None)) == (w.opened, w.closed)
        assert g.is_long == (w.side > 0) and g.pnl_points == pytest.approx(w.points - 0.5)       # one tick each side
        assert (g.exit_reason.value == "EOD") == (w.why == "cierre")
    assert [k for k, _ in heard].count("open") == [k for k, _ in heard].count("close") == len(got)
    # restarting reads the same record: no fixed stop, so no loss is "impossible"
    again = PaperTradeTracker(store_dir=tmp_path / "ghost" / SPEC.id / "paper")
    assert len(again.closed_trades) == len(got)


@pytest.mark.parametrize("seed", [2, 5, 7])
def test_set_up_30_is_set_up_29_with_its_stop(tmp_path, seed):
    spec = next(s for s in load_specs("ghost") if s.setup == 30)
    assert spec.vs == 29 and spec.settings == {"stop": 0.25}
    df = _real_days(32, seed)
    start = df.index.normalize().unique()[20]
    want = [t for t in trend.simulate(df, extra=trend.Extra(stop=0.1)) if t.opened >= start]
    clock = {"now": start}
    rt = _bot(tmp_path, df, clock, spec)
    assert rt.stop_pct == 0.25
    rt.stop_pct = 0.1                                             # tighter, so more of them go
    _feed(rt, df, start, [], clock, SPEC=spec)
    got = rt.paper_tracker.closed_trades
    assert len(got) == len(want) and sum(t.why == "stop" for t in want) >= 1
    for g, w in zip(got, want):
        # a stop shows the minute it closed, one after the backtest's (the minute it opened)
        z = w.closed + (ONE if w.why == "stop" else 0 * ONE)
        assert (g.opened_at.tz_localize(None), g.closed_at.tz_localize(None)) == (w.opened, z)
        assert g.pnl_points == pytest.approx(w.points - 0.5) and (g.exit_reason.value == "STOP") == (w.why == "stop")
    t = next(t for t in got if t.exit_reason.value == "STOP")
    text = alert_note(spec.label, "open", t, {"5 MNQ": 10.0}, [])[1]
    assert "1. Stop fijo" in text and "4. Sin objetivo" in text and "No tiene stop" not in text
    assert "🛑 Stop" in alert_note(spec.label, "close", t, {"5 MNQ": 10.0}, [t])[1]


def test_a_late_bar_enters_nothing_but_always_exits(tmp_path):
    df = _real_days(34, 3)
    start = df.index.normalize().unique()[20]
    trades = [t for t in trend.simulate(df) if t.opened >= start]
    clock = {"now": start}
    # asleep all day, woken up 20 minutes after an entry: it is gone
    t = trades[0]
    rt = _bot(tmp_path / "a", df, clock)
    seen = df[df.index < t.opened + pd.Timedelta(minutes=20)]
    clock["now"] = seen.index[-1]
    _feed(rt, seen, seen.index[-1], [], clock)
    assert not rt.paper_tracker.open_trades and not rt.paper_tracker.closed_trades
    # it entered on time and slept until the next day: closed at its own minute and price
    rt = _bot(tmp_path / "b", df, clock)
    seen = df[df.index < t.opened]
    clock["now"] = seen.index[-1]
    _feed(rt, seen, seen.index[-1], [], clock)
    assert len(rt.paper_tracker.open_trades) == 1
    rt = _bot(tmp_path / "b", df, clock)                          # and restarted
    seen = df[df.index < t.opened.normalize() + pd.Timedelta(days=1, hours=8, minutes=30)]
    if seen.index[-1].normalize() == t.opened.normalize():
        seen = df[df.index <= df.index[df.index.searchsorted(seen.index[-1]) + 1]]
    _feed(rt, seen, seen.index[-1], [], clock)
    c = rt.paper_tracker.closed_trades[0]
    assert c.closed_at.tz_localize(None) == t.closed and c.pnl_points == pytest.approx(t.points - 0.5)


def test_without_the_14_days_it_waits(tmp_path):
    df = _real_days(20, 4)
    clock = {"now": df.index[-1]}
    rt = _bot(tmp_path, df, clock)

    def down(sym):
        raise ConnectionError("no")
    rt.fetch = down
    day = df[df.index.normalize() == df.index[-1].normalize()]
    _feed(rt, df.iloc[-530 * 5:], day.index[200], [], clock)
    assert not rt.paper_tracker.closed_trades and not rt.paper_tracker.open_trades
    assert "faltan datos" in rt.ghost_last_decision["NQ"]["no_trade_reasons"][0]


def test_messages_say_the_rule_and_that_there_is_no_stop(tmp_path):
    df = _real_days(34, 5)
    start = df.index.normalize().unique()[25]
    clock = {"now": start}
    rt = _bot(tmp_path, df, clock)
    _feed(rt, df, start, [], clock)
    t = rt.paper_tracker.closed_trades[0]
    title, text, _ = alert_note(SPEC.label, "open", t, {"5 MNQ": 10.0}, [])
    assert title.startswith(("🟢", "🔴")) and "Set up 29 · TENDENCIA" in title
    assert "No tiene stop fijo" in text and "15:55" in text and "None" not in text and "—" not in text
    out = tt.exit_text({**t.to_dict(), "exit_reason": "INVALIDATION"}, 10.0, "5 MNQ")
    assert "Volvió a lo normal" in out
    rt._shadow_bars = df.set_axis((df.index + ONE).tz_localize("America/New_York"))
    assert rt._shadow_chart(SPEC, rt, "open", t) and rt._shadow_chart(SPEC, rt, "close", t)


def test_its_backtest_is_the_nine_new_ones_not_the_fvg_replay(tmp_path):
    assert 29 not in [s["setup"] for s in BacktestManager(tmp_path).setups()]


def test_yahoo_month(monkeypatch):
    from signal_engine.live import yahoo_adapter as y
    asked = []

    def fake(ticker, timeout, interval="1m", span="5d"):
        asked.append((ticker, interval, span))
        ts = [int(pd.Timestamp(f"2024-12-02 14:{m}", tz="UTC").timestamp()) for m in (30, 35, 40)]
        q = {k: [1.0, None, 3.0] for k in ("open", "high", "low", "close", "volume")}
        return json.dumps({"chart": {"result": [{"timestamp": ts, "indicators": {"quote": [q]}}]}}).encode()
    monkeypatch.setattr(y, "_urllib_transport", fake)
    df = y.five_minute_month("NQ")
    assert asked == [("NQ=F", "5m", "1mo")] and list(df.index) == [pd.Timestamp("2024-12-02 09:30")]
