"""Funded-account calculator (scripts/fondeo.py)."""
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("fondeo", ROOT / "scripts" / "fondeo.py")
fd = importlib.util.module_from_spec(spec)
sys.modules["fondeo"] = fd
spec.loader.exec_module(fd)


def _run(pts, start="2024-01-02"):
    days = pd.bdate_range(start, periods=len(pts), tz="America/New_York") + pd.Timedelta(hours=15)
    cum = np.cumsum(pts)
    return {"meta": {"strategy": "Set up 21 · FVG 15 PLAN", "start": "a", "end": "b"},
            "equity": [{"t": d.isoformat(), "cum_pts": float(c)} for d, c in zip(days, cum)]}


def test_pass_and_fail_follow_the_rules():
    # +100 pts a trade with 1 MNQ = +$200: $1,500 needs 8 trades
    assert fd.evaluate(np.array([100.0] * 20), 0, 2.0, 1500, 1500) == ("pasa", 8)
    # −$200 a trade: the $1,500 limit is hit on the 8th
    assert fd.evaluate(np.array([-100.0] * 20), 0, 2.0, 1500, 1500) == ("falla", 8)
    # the limit trails the best balance, but never above the starting balance
    up_then_down = np.array([300.0, 300.0, -400.0, -400.0, -400.0])   # +1200, then down
    assert fd.evaluate(up_then_down, 0, 2.0, 5000, 1500) == ("falla", 4)


def test_every_day_starts_an_evaluation_and_more_contracts_pass_faster_or_fail():
    rng = np.random.default_rng(3)
    run = _run(rng.normal(8, 60, 600))
    trades = fd.trades_of(run)
    assert len(trades) == 600 and abs(trades["pts"].sum() - run["equity"][-1]["cum_pts"]) < 1e-6
    one, three = fd.simulate(trades, 1, 1500, 1500), fd.simulate(trades, 3, 1500, 1500)
    assert 0 < one["tries"] <= 600 and 0 <= one["pass_rate"] <= 1
    assert three["days_pass"] <= one["days_pass"]
    text = fd.report(run, "25K", [1, 2, 3], 1500, 1500, 100)
    assert "Calculadora de fondeo" in text and "Set up 21" in text and "costo por cuenta" in text


def test_the_dashboard_button_runs_it(tmp_path):
    from signal_engine.api import maintenance
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    (tmp_path / "signal_engine").symlink_to(ROOT / "signal_engine")
    d = tmp_path / "data_store" / "backtests"
    d.mkdir(parents=True)
    (d / "20261221-120000.json").write_text(json.dumps(_run([50.0, -30.0] * 200)))
    text = maintenance.report(tmp_path, "20261221-120000", "fondeo")
    assert "Cuenta 25K" in text and "Cuenta 150K" in text
