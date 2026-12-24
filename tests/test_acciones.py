"""FVG 15 on stocks (scripts/acciones.py) and its dashboard launcher."""
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from signal_engine.api.app import create_app
from signal_engine.api.backtest import BacktestManager
from signal_engine.config.schema import EngineConfig

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("acciones_script", ROOT / "scripts" / "acciones.py")
A = importlib.util.module_from_spec(spec)
sys.modules["acciones_script"] = A
spec.loader.exec_module(A)


def _bars(rows, start="2026-12-01 11:00"):
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float,
                        index=pd.date_range(start, periods=len(rows), freq="5min"))


def _random(seed, days=30, px=200.0):
    r = np.random.default_rng(seed)
    idx = pd.DatetimeIndex([t for d in pd.bdate_range("2026-10-01", periods=days)
                            for t in pd.date_range(d + pd.Timedelta("9h30min"), periods=78, freq="5min")])
    c = px * np.exp(np.cumsum(r.normal(0, .0016, len(idx))))
    o = np.r_[px, c[:-1]]
    w = abs(r.normal(0, .0008, (2, len(idx))))
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) * (1 + w[0]), "low": np.minimum(o, c) * (1 - w[1]),
                         "close": c}, index=idx)


def test_one_trade_from_entry_to_exit():
    cost = lambda px: px * A.SLIP  # noqa: E731
    # halfway (106) closes 40 %, then the target (112)
    px, why, _ = A.walk(_bars([[100, 107, 99, 106], [106, 113, 105, 112]]), True, 100, 96, 112)
    assert why == "objetivo" and px == pytest.approx(.4 * 106 + .6 * 112)
    # halfway, then back to the entry: what is left leaves at the entry
    px, why, _ = A.walk(_bars([[100, 107, 99, 106], [106, 106, 99, 100]]), True, 100, 96, 112)
    assert why == "entrada" and px == pytest.approx(.4 * 106 + .6 * (100 - cost(100)))
    # stop and target in the same candle: the stop
    assert A.walk(_bars([[100, 113, 95, 112]]), True, 100, 96, 112)[1] == "stop"
    # a short that jumps over its stop fills at the jump, not at the stop
    px, why, _ = A.walk(_bars([[100, 101, 99, 100], [106, 107, 105, 106]]), False, 100, 104, 88)
    assert why == "stop" and px == pytest.approx(106 + cost(106))
    # the end of the day
    px, why, at = A.walk(_bars([[100, 101, 99, 100], [101, 102, 100, 101]], "2026-12-01 15:50"), True, 100, 96, 112)
    assert why == "cierre" and at.strftime("%H:%M") == "15:55" and px == pytest.approx(101 - cost(101))


def test_no_trade_uses_the_future_or_sleeps_open():
    p, m5 = EngineConfig.load(strategy="zones").setups.zone_retrace, _random(1)
    T = A.trades_of("X", m5, p)
    assert len(T) > 5 and {t.side for t in T} == {"LONG", "SHORT"}
    for t in T:
        assert t.opened[:10] == t.closed[:10] and A.FIRST <= t.opened[11:16] <= A.LAST
        assert t.closed[11:16] <= A.FLAT
        risk, prize = abs(t.entry - t.stop), abs(t.target - t.entry)
        assert prize == pytest.approx(3 * risk, abs=.05)
    # cutting the data right after a signal gives the same entry
    cut = pd.Timestamp(T[4].opened)
    again = A.trades_of("X", m5[m5.index <= cut], p)
    assert (again[4].opened, again[4].entry, again[4].stop) == (T[4].opened, T[4].entry, T[4].stop)
    assert all(t.side == "LONG" for t in A.trades_of("X", m5, p, shorts=False))


def test_the_account_never_holds_more_than_it_can_and_leverage_scales():
    data = {k: _random(i) for i, k in enumerate("ABCDE")}
    r = A.run(data, 1000, 2, True, 2)
    one, two, four = r["leverages"]
    assert two["usd"] == pytest.approx(r["total"]["usd"]) and four["dd"] == pytest.approx(4 * one["dd"])
    assert r["size"] == 1000 and sum(s["usd"] for s in r["names"]) == pytest.approx(r["total"]["usd"])
    assert r["halves"][0]["n"] + r["halves"][1]["n"] == r["total"]["n"]
    p = EngineConfig.load(strategy="zones").setups.zone_retrace
    T = A.choose([t for k, d in data.items() for t in A.trades_of(k, d, p)], 2)
    for t in T:
        assert sum(o.opened <= t.opened < o.closed for o in T) <= 2
    json.dumps(r, allow_nan=False)


def test_new_candles_are_added_and_a_split_is_fixed():
    a = _random(3, days=4)
    new = a.iloc[100:] / 10                                   # a 10-for-1 split since then
    m = A.merge(a.iloc[:200], new)
    assert len(m) == len(a) and m["close"].iloc[0] == pytest.approx(a["close"].iloc[0] / 10)


def test_from_the_dashboard(tmp_path):
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    c = TestClient(create_app(None, backtests=BacktestManager(tmp_path)))
    assert c.get("/api/acciones/status").json()["state"] == "idle"
    assert c.get("/api/acciones/result").json() == {"result": None}
    for q in ("apalancamiento=20", "capital=1", "acciones=NVDA;rm"):
        assert c.post("/api/acciones/run?" + q).status_code == 400
