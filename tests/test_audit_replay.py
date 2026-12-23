"""The historical replay closes when the live bot does, charges costs once, is
fast without changing one trade, and its "what if" tables agree with it."""
import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("audit_replay", ROOT / "scripts" / "audit_real_data.py")
A = importlib.util.module_from_spec(spec)
sys.modules["audit_replay"] = A
spec.loader.exec_module(A)


def _market(root: Path, seed: int, days: int = 6) -> Path:
    rng = np.random.default_rng(seed)
    idx = pd.DatetimeIndex([t for d in pd.bdate_range("2026-01-05", periods=days)
                            for t in pd.date_range(d + pd.Timedelta(hours=9, minutes=30),
                                                   d + pd.Timedelta(hours=16, minutes=59), freq="1min")])
    n = len(idx)
    drift = np.repeat(rng.normal(0, 2.2, n // 40 + 1), 40)[:n]
    c = 24000 + np.cumsum(drift + rng.normal(0, 7, n))
    o = np.r_[24000, c[:-1]] + rng.normal(0, 1.5, n)
    q = lambda x: np.round(x * 4) / 4
    (root / "NQ").mkdir()
    pd.DataFrame({"open": q(o), "high": q(np.maximum(o, c) + abs(rng.normal(0, 3, n))),
                  "low": q(np.minimum(o, c) - abs(rng.normal(0, 3, n))), "close": q(c), "volume": 1000},
                 index=idx).rename_axis("datetime").to_csv(root / "NQ" / "SYN_1m.csv")
    return root


@pytest.mark.parametrize("seed,setup", [(1, 10), (3, 20)])
def test_fast_replay_makes_the_same_trades_and_the_table_agrees(tmp_path, seed, setup):
    root, sp = _market(tmp_path, seed), A.setup_spec(setup)
    run = lambda slow: A.replay("NQ", A.CsvProvider(root), "SYN", sp["strategy"],
                                overrides=sp["overrides"], every_minute=slow)
    rows = lambda tr: [(t.signal_id, t.opened_at, t.closed_at, t.exit_price, t.pnl_points,
                        t.exit_reason) for t in tr.closed_trades]
    slow, fast = run(True), run(False)
    assert rows(fast[4]) == rows(slow[4]) and len(rows(fast[4])) >= 3
    cfg, _de, bars, _steps, tr, _c, decisions, _i = fast
    at_close = {t.closed_at.strftime("%H:%M") for t in tr.closed_trades if t.exit_reason.value == "EOD"}
    assert at_close <= {"16:55"}                                  # the live bot's own flat
    arr, real = A._Arrays(bars), {t.signal_id: t for t in tr.closed_trades}
    for d in decisions:                                          # "config actual" = the replay
        if d.signal is not None and d.signal.signal_id in real:
            sim = A._simulate(d.signal, cfg, arr, {})
            assert sim.pnl_points == pytest.approx(real[d.signal.signal_id].pnl_points)
    # every rule of the tables: jumping to the minutes that matter = minute by minute
    n = 0
    for d in decisions:
        if d.signal is None:
            continue
        rules = [p(d.signal) if callable(p) else p for p in A.STOP_POLICIES.values()] + [A._FLAT]
        for rule in rules:
            a, b = (A._simulate(d.signal, cfg, arr, rule, every_minute=e) for e in (False, True))
            assert (a is None) == (b is None)
            if a is not None:
                n += 1
                assert (a.pnl_points, a.closed_at, a.exit_reason) == (b.pnl_points, b.closed_at, b.exit_reason), rule
    assert n > 30


def test_slippage_is_charged_once():
    from signal_engine.config.schema import EngineConfig
    zones, classic = EngineConfig.load(strategy="zones"), EngineConfig.load()
    assert zones.ghost.slippage_points == 0.25
    assert A.round_trip_cost(zones, "NQ") == 0.75                 # commission only
    if not classic.ghost.slippage_points:
        assert A.round_trip_cost(classic, "NQ") in (1.25, 0.75)


def test_only_the_needed_days_are_read(tmp_path):
    root = _market(tmp_path, 1, days=30)
    df = A.DatedCsv(root, "2026-02-02", "2026-02-03").get_raw_bars("NQ", "1m", "SYN")
    assert df.index[0] >= pd.Timestamp("2026-01-21") and df.index[-1] < pd.Timestamp("2026-02-08")
    pd.read_csv(root / "NQ" / "SYN_1m.csv", index_col="datetime", parse_dates=True).to_parquet(
        root / "NQ" / "SYN_1m.parquet", row_group_size=2000)
    pq = A.DatedCsv(root, "2026-02-02", "2026-02-03").get_raw_bars("NQ", "1m", "SYN")
    pd.testing.assert_frame_equal(pq, df, check_freq=False)
