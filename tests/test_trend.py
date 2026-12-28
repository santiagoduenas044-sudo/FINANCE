"""TENDENCIA (signal_engine/trend.py): two separate versions, the same trades."""
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from signal_engine import trend

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("lab_for_trend", ROOT / "scripts" / "strategy_lab.py")
lab = importlib.util.module_from_spec(spec)
sys.modules["lab_for_trend"] = lab
spec.loader.exec_module(lab)


def _market(days=70, seed=2, start="2024-01-08"):
    rng = np.random.default_rng(seed)
    idx = pd.DatetimeIndex([t for d in pd.bdate_range(start, periods=days) for t in pd.date_range(d + pd.Timedelta("8h"), periods=530, freq="1min")])
    push = np.repeat(rng.normal(0, 1.2, len(idx) // 60 + 1), 60)[:len(idx)]
    c = 17000 + np.cumsum(rng.normal(0, 5, len(idx)) + push)
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + 2, "low": np.minimum(o, c) - 2, "close": c,
                         "volume": rng.integers(1, 900, len(idx)).astype(float)}, index=idx)


@pytest.mark.parametrize("seed,mult,every", [(1, 1.0, 30), (2, 1.25, 30), (3, 1.0, 15), (4, 1.5, 15)])
def test_both_versions_make_the_same_trades(seed, mult, every):
    df = _market(seed=seed)
    a = lab.trend_band(lab.Market(df), mult, every)
    b = trend.simulate(df, mult, every, short_days=False)
    assert len(a) == len(b) > 20
    for x, y in zip(a, b):
        assert x[0] == str(y.opened.date()) and x[1] == pytest.approx(y.points) and x[3] == y.opened.hour


def test_the_future_changes_nothing():
    df = _market()
    full = trend.simulate(df)
    for t in full[5::12]:
        cut = trend.simulate(df[df.index <= t.opened + pd.Timedelta("1min")])    # nothing later than the entry
        assert (cut[-1].opened, cut[-1].entry, cut[-1].side, cut[-1].line) == (t.opened, t.entry, t.side, t.line)
        # and the exit is known from what came before it
        cut = [x for x in trend.simulate(df[df.index <= t.closed]) if x.opened == t.opened]
        assert (cut[0].closed, cut[0].exit) == (t.closed, t.exit)


def test_hours_and_short_days():
    df = _market(days=60, start="2024-10-01")                         # Thanksgiving and the day after
    for t in trend.simulate(df):
        a, z = t.opened.strftime("%H:%M"), t.closed.strftime("%H:%M")
        assert "10:00" <= a <= "15:30" and z <= "15:55" and t.opened.date() == t.closed.date()
        if str(t.opened.date()) in ("2024-11-28", "2024-11-29"):
            assert a < "12:00" and z <= "12:55"


def test_the_rule():
    assert trend.decide(0, 101, 100, 100.5, 99) == 1 and trend.decide(0, 101, 102, 100.5, 99) == 0
    assert trend.decide(1, 100.6, 100, 100.5, 99) == 1 and trend.decide(1, 100.4, 100, 100.5, 99) == 0
    assert trend.decide(1, 98, 99.5, 100.5, 99) == -1                # straight from buy to sell
    top, bottom = trend.band(100, 102, 0.01)
    assert (top, bottom) == (pytest.approx(103.02), 99)


def test_every_new_idea_becomes_a_backtest(tmp_path):
    from signal_engine.output.backtest_pdf import build_backtest_pdf
    from signal_engine.output.cuando import cuts
    df = _market(days=80)
    night = pd.DataFrame(index=pd.DatetimeIndex([t for d in pd.bdate_range("2024-01-08", periods=80)
                                                 for t in pd.date_range(d + pd.Timedelta("18h"), periods=60, freq="1min")]))
    df = pd.concat([df, night]).sort_index().ffill().bfill()
    mk = lab.Market(df)
    rows, ideas = [], {}
    for name, sig, be in lab.variants_nuevas(mk):
        raw = [(d, p - 1.0, *r) for d, p, *r in sig] if isinstance(sig, lab.Done) else lab.run(mk, sig, 1.0, "rth", be_at=be)
        ys = {"2024": lab.stats([t[1] for t in raw])}
        rows.append({"name": name, "all": lab.stats([t[1] for t in raw]), "years": ys, "steady": lab.steady(ys)})
        ideas[name] = (sig, {"be_at": be})
    ids = lab.save_runs(mk, rows, ideas, tmp_path, 1.0, "rth")
    assert {i.split("-i-")[1] for i in ids} >= {"tendencia", "noche", "trampa"} and not any("fvg" in i for i in ids)
    runs = []
    for i in ids:
        r = json.loads((tmp_path / f"{i}.json").read_text())
        name = r["meta"]["setup"]
        assert r["total"]["n"] == len(r["equity"]) and r["equity"][-1]["cum_pts"] == pytest.approx(r["total"]["pts"])
        if name != "TENDENCIA":                                  # the same trades as the comparison, at the set ups' costs
            mid = next(f["mid"] for f in lab.families(rows) if f["name"] == name)
            assert r["total"]["n"] == mid["n"] and r["total"]["pts"] == pytest.approx(mid["net"] - .25 * mid["n"])
        else:
            assert r["total"]["pts"] == pytest.approx(sum(t.points - 1.25 for t in trend.simulate(df)))
        c = cuts(r, tmp_path / f"{i}.shadow.csv")
        assert sum(v[0] for v in c["hora"]["all"].values()) == pytest.approx(r["total"]["pts"] * 10)
        runs.append({**r, "cuts": c})
    assert build_backtest_pdf(runs).startswith(b"%PDF") and build_backtest_pdf(runs[:1]).startswith(b"%PDF")
