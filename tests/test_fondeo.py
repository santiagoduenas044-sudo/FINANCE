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


ACC = {"target": 1500.0, "limit": 1000.0, "daily": 500.0, "price": 390.0, "activation": 109.0, "max": 10}


def _days(*per_day, first=738000):
    return [(first + i, list(p)) for i, p in enumerate(per_day)]


def test_pass_fail_and_expiry_follow_the_rules():
    # +100 pts a day with 1 MNQ = +$200: $1,500 needs 8 days
    assert fd.evaluate(_days(*[[100.0]] * 20), 0, 1, ACC) == ("pasa", 8)
    # −$200 a day: the $1,000 limit falls on the 5th
    assert fd.evaluate(_days(*[[-100.0]] * 20), 0, 1, ACC) == ("falla", 5)
    # the limit follows the best daily close: +$1,200, then −$1,000 from there
    assert fd.evaluate(_days([300.0], [300.0], [-200.0], [-200.0], [-200.0]), 0, 1, ACC) == ("falla", 5)
    # a slow winner runs out of its 30 days
    assert fd.evaluate(_days(*[[10.0]] * 60), 0, 1, ACC) == ("vence", 30)
    # past the daily loss limit the rest of the day is not traded
    assert fd.evaluate(_days([-250.0, 5000.0], [0.0]), 0, 1, ACC)[0] == "sin terminar"


def test_it_finds_the_best_size_and_the_cost_counts_the_misses():
    rng = np.random.default_rng(3)
    run = _run(rng.normal(12, 60, 600))
    trades = fd.trades_of(run)
    assert len(trades) == 600 and abs(trades["pts"].sum() - run["equity"][-1]["cum_pts"]) < 1e-6
    days = fd.by_day(trades)
    best, one = fd.best_size(days, ACC), fd.simulate(days, 1, ACC)
    assert best["pass_rate"] >= one["pass_rate"] and best["contracts"] <= fd.sane_max(days, ACC)
    assert abs(best["pass_rate"] + best["fail_rate"] + best["expire_rate"] - 1) < 1e-9
    text = fd.report(run, "25K", 90)
    assert "Set up 21" in text and "$390 con 90 % de descuento = $39" in text and "← mejor" in text


def test_the_size_is_one_the_account_can_bear():
    days = _days(*[[50.0], [-50.0]] * 100)                  # −$100 per MNQ on a loss
    assert fd.sane_max(days, ACC) == 2                      # a quarter of $1,000
    assert fd.sane_max(_days(*[[300.0], [-300.0]] * 9), ACC) == 1
    assert fd.by_luck(ACC) == 0.4


def test_the_dashboard_button_runs_it(tmp_path):
    from signal_engine.api import maintenance
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    (tmp_path / "signal_engine").symlink_to(ROOT / "signal_engine")
    d = tmp_path / "data_store" / "backtests"
    d.mkdir(parents=True)
    (d / "20261221-120000.json").write_text(json.dumps(_run([50.0, -30.0] * 200)))
    text = maintenance.report(tmp_path, "20261221-120000", "fondeo")
    assert "Apex 25K" in text and "Apex 150K" in text

