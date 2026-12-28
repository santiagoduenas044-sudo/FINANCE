"""Backtest > Mejorar (scripts/mejorar.py): one change at a time, and the mix."""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import mejorar as mj  # noqa: E402

from signal_engine import trend  # noqa: E402
from signal_engine.api.app import create_app  # noqa: E402
from signal_engine.api.backtest import BacktestManager  # noqa: E402
from signal_engine.trend import Extra  # noqa: E402
from tests.test_trend import _market  # noqa: E402


def test_without_changes_it_is_set_up_29():
    df = _market(seed=7)
    a, b = trend.simulate(df), trend.simulate(df, extra=Extra(), ready=trend.sessions(df))
    assert a == b and len(a) > 20 and mj.CHANGES[0][2] == Extra()


def test_a_stop_never_loses_more_than_a_jump():
    df = _market(seed=7)
    free, tight = trend.simulate(df), trend.simulate(df, extra=Extra(stop=0.25))
    hit = [t for t in tight if t.why == "stop"]
    assert hit
    for t in hit:
        stop = t.entry * (1 - t.side * 0.0025)
        b = df.loc[t.closed]
        assert (b["low"] <= stop) if t.side > 0 else (b["high"] >= stop)
        assert t.exit == pytest.approx(min(stop, b["open"]) if t.side > 0 else max(stop, b["open"]))
        held = df.loc[t.opened:t.closed].iloc[:-1]                # no earlier minute touched it
        assert (held["low"] > stop).all() if t.side > 0 else (held["high"] < stop).all()
        assert t.worst == pytest.approx(-t.points)
    # a trade the stop never touched is the same trade as without it
    same = {t.opened: t for t in free}
    for t in tight:
        if t.why != "stop" and t.opened in same:
            assert t == same[t.opened]


def test_the_other_changes():
    df = _market(seed=7)
    one = trend.simulate(df, extra=Extra(one=True))
    assert len({t.opened.date() for t in one}) == len(one)
    assert all(t.opened.hour == 10 for t in trend.simulate(df, extra=Extra(last=659)))
    even = [t for t in trend.simulate(df, extra=Extra(even=0.25)) if t.why == "stop"]
    assert even and all(t.points <= 0 and t.best >= t.entry * 0.0025 - 1e-6 for t in even)
    # nothing it does uses the future
    for t in trend.simulate(df, extra=Extra(stop=0.25, even=0.5))[3::9]:
        cut = trend.simulate(df[df.index <= t.closed + pd.Timedelta("1min")], extra=Extra(stop=0.25, even=0.5))[-1]
        assert (cut.opened, cut.closed, cut.exit) == (t.opened, t.closed, t.exit)


def _h(*nets_dds):
    return {"by_month": {}, "net": sum(n for n, _ in nets_dds), "halves": [{"net": n, "dd": d} for n, d in nets_dds]}


def test_a_change_must_win_in_both_halves(monkeypatch):
    monkeypatch.setattr(mj, "sure", lambda a, b: 0.99)
    now = _h((100, 10), (100, 10))
    assert mj.verdict(now, _h((110, 8), (100, 8))) == "mejora"
    assert mj.verdict(now, _h((300, 8), (90, 10))) == "igual"          # only the first half
    assert mj.verdict(now, _h((60, 2), (60, 2))) == "igual"            # safer, but it gives up the money
    assert mj.verdict(now, _h((80, 12), (80, 12))) == "peor"
    monkeypatch.setattr(mj, "sure", lambda a, b: 0.8)
    assert mj.verdict(now, _h((110, 8), (100, 8))) == "suerte"


def test_noise_is_not_an_improvement():
    rng, months = np.random.default_rng(3), [f"{y}-{m:02d}" for y in range(2018, 2027) for m in range(1, 13)]
    of = lambda v: {"by_month": dict(zip(months, v))}                        # noqa: E731
    base = rng.normal(1400, 5000, len(months))
    assert 0.2 < mj.sure(of(base), of(rng.normal(1400, 5000, len(months)))) < 0.95
    assert mj.sure(of(base), of(np.maximum(base, -1500))) > 0.95              # the same money without the bad months
    assert mj.sure(of(base), of(base)) == 0


def test_an_open_trades_worst_moment_can_lose_the_account():
    acc = {"target": 3000.0, "limit": 2000.0, "daily": 1000.0}
    fine = [(1, [(1600.0, 10.0)])]
    assert mj.attempt(fine, 0, 1, acc) == "pasa"
    assert mj.attempt([(1, [(1600.0, 1000.0)])], 0, 1, acc) == "falla"     # it was 2,000 down before winning
    # the limit follows the best closing balance
    assert mj.attempt([(1, [(1000.0, 0.0)]), (2, [(-499.0, 499.0)]), (3, [(-499.0, 499.0)]), (4, [(0.0, 5.0)])], 0, 1, acc) == "falla"
    assert mj.attempt([(1, [(1.0, 0.0)]), (40, [(1.0, 0.0)])], 0, 1, acc) == "vence"


def _saved(folder, trades, start="2018-01-01", rid="20260101-000000", setup=10, engine=2):
    folder.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(trades).to_csv(folder / f"{rid}.shadow.csv", index=False)
    (folder / f"{rid}.json").write_text(json.dumps({"meta": {
        "engine": engine, "symbol": "NQ", "strategy": f"Set up {setup} · FVG 15 VWAP", "start": start, "end": "2026-12-16"}}))


def test_the_fvg_run_and_what_tendencia_held(tmp_path):
    row = lambda d, m, s, p, ok=True: {"approved": ok, "date": d, "minute": m, "direction": s, "pnl_pts": p}  # noqa: E731
    _saved(tmp_path, [row("2024-01-08", 640, "LONG", 11.25), row("2024-01-08", 700, "SHORT", 5), row("2024-01-08", 640, "LONG", 9, False),
                      row("2024-01-09", 600, "LONG", 5)])
    _saved(tmp_path, [], start="2025-01-01", rid="20260201-000000")           # newer, but shorter
    _saved(tmp_path, [], rid="20260301-000000", setup=9)
    rid, meta, f = mj.fvg_run(tmp_path)
    assert rid == "20260101-000000" and list(f["pts"]) == [10.0, 3.75, 3.75]     # approved only, costs out
    t = lambda x: pd.Timestamp(x)                                             # noqa: E731
    tr = pd.DataFrame({"a": [t("2024-01-08 10:30")], "z": [t("2024-01-08 11:40")], "side": [1]})
    assert list(mj.with_trend(f, tr)) == [1, 0, 0]                            # 11:40 is already out
    assert mj.fvg_run(tmp_path / "nada") is None


def test_the_mix_adds_day_by_day():
    days = [str(d.date()) for d in pd.bdate_range("2021-01-04", periods=800)]
    rng = np.random.default_rng(1)
    at = [pd.Timestamp(d) + pd.Timedelta(hours=11) for d in days]
    tr = pd.DataFrame({"day": days, "a": at, "z": [x + pd.Timedelta(hours=1) for x in at], "side": 1, "pts": rng.normal(5, 60, 800)})
    fv = pd.DataFrame({"day": days, "a": at, "side": np.where(np.arange(800) % 2, 1, -1), "pts": rng.normal(5, 60, 800)})
    m = mj.mix(tr, fv)
    by = {r["name"]: r for r in m["rows"]}
    a, b = by["Solo TENDENCIA"], by["Solo FVG 15"]
    assert a["net"] == pytest.approx(tr["pts"].sum() * 10) and by["Los dos completos"]["net"] == pytest.approx(a["net"] + b["net"])
    assert by["Mezcla 3 y 2"]["net"] == pytest.approx(0.6 * a["net"] + 0.4 * b["net"])
    assert by["Mezcla 3 y 2, de acuerdo"]["net"] == pytest.approx(0.6 * a["net"] + 4 * fv["pts"][1::2].sum())
    assert abs(m["corr"]) < 0.15 and m["agree"]["mismo"]["n"] == m["agree"]["contra"]["n"] == 400
    assert "error" in mj.mix(tr, fv.assign(day="1999-01-01"))


def test_from_the_dashboard(tmp_path):
    c = TestClient(create_app(None, backtests=BacktestManager(tmp_path)))
    assert c.get("/api/mejorar/result").json()["result"] is None
    assert "Databento" in c.post("/api/mejorar/run").json()["detail"]
    # a result from before the PDF
    (tmp_path / "data_store" / "mejorar").mkdir(parents=True)
    (tmp_path / "data_store" / "mejorar" / "20260101-000000.json").write_text("{}")
    assert "Repite" in c.get("/api/mejorar/pdf/status").json()["detail"] and c.get("/api/mejorar/pdf").status_code == 409


def test_its_pdf(tmp_path, monkeypatch):
    import subprocess
    import time
    df = _market(days=70, seed=7)
    monkeypatch.setattr(mj, "CHANGES", mj.CHANGES[:3])
    import strategy_lab
    monkeypatch.setattr(strategy_lab, "load_1m", lambda *a: df)
    out = tmp_path / "data_store" / "mejorar" / "20260101-000000.json"
    out.parent.mkdir(parents=True)
    monkeypatch.setattr(sys, "argv", ["mejorar.py", "--runs-dir", str(tmp_path / "nada"), "--json-out", str(out)])
    assert mj.main() == 0
    res = json.loads(out.read_text())
    run = json.loads((out.parent / "runs" / f"{res['pdf'][1]}.json").read_text())
    assert run["total"]["n"] == res["changes"][1]["n"] and run["total"]["pts"] * 10 == pytest.approx(res["changes"][1]["net"])
    c = TestClient(create_app(None, backtests=BacktestManager(tmp_path)))
    for _ in range(60):
        st = c.get("/api/mejorar/pdf/status").json()
        if st["state"] != "working":
            break
        time.sleep(0.5)
    assert st["state"] == "ready", st
    f = tmp_path / "x.pdf"
    f.write_bytes(c.get("/api/mejorar/pdf").content)
    try:
        text = subprocess.run(["pdftotext", "-layout", str(f), "-"], capture_output=True, text=True).stdout
    except FileNotFoundError:
        pytest.skip("pdftotext")
    assert "Mejorar TENDENCIA" in text and "Stop 0.25 %" in text and "Falta el backtest" in text


def test_orders_placed_late():
    df = _market(seed=7)
    now, late = trend.simulate(df, extra=Extra()), trend.simulate(df, extra=Extra(late=10))
    ten = pd.Timedelta(minutes=10)
    kept = {t.opened: t for t in late}
    assert len(late) > 20
    for t in now:
        z = kept.get(t.opened + ten)
        if z is None:
            continue                                                # too close to the end of the day
        assert z.side == t.side and z.entry == df.loc[t.opened + ten, "open"]
        assert z.closed == (t.closed if t.why == "cierre" else t.closed + ten)      # 15:55 needs no message
    # the stop is an order already placed: it does not wait for the hand
    for t in trend.simulate(df, extra=Extra(stop=0.1, late=10)):
        if t.why == "stop":
            stop = t.entry * (1 - t.side * 0.001)
            assert t.side * (t.exit - stop) <= 1e-9
            assert (df.loc[t.opened:t.closed, "low"].iloc[:-1] > stop).all() if t.side > 0 else True


def test_accounts_and_their_first_payout():
    by = {a["name"]: a for a in mj.FUNDED}
    eod, live, free = by["Apex 50K EOD"], by["Instantánea, límite en vivo"], by["50K sin fecha límite"]
    won = lambda *a: mj.payout(*a)[0]                                      # noqa: E731
    day = lambda *t: [(1 + i, x) for i, x in enumerate(t)]                 # noqa: E731
    # +1,600 at its best and back to +10: the live limit went up to 100 and it is lost; the end-of-day one goes on
    run = [(5.0, 1.0, 800.0)]
    assert won(day(run), 0, 1, live) == "pierde" and won(day(run), 0, 1, eod) == "sin terminar"
    assert won(day([(150.0, 1.0, 150.0)], [(150.0, 1.0, 150.0)]), 0, 1, live) == "cobra"      # 300 and 300
    assert won(day([(250.0, 1.0, 250.0)], [(25.0, 1.0, 25.0)]), 0, 1, live) == "sin terminar"   # one day is 91 %
    lost = [(-300.0, 300.0, 0.0), (-250.0, 250.0, 0.0)]                                               # -1,100 in a day
    assert won(day(lost), 0, 1, live) == "pierde"
    assert won(day([(-500.0, 500.0, 0.0), (-900.0, 900.0, 0.0)]), 0, 1, eod) == "sin terminar"  # paused at -1,000
    five = [[(260.0, 1.0, 260.0)]] * 5
    assert won(day(*five), 0, 1, eod) == "cobra" and won(day(*five[:4]), 0, 1, eod) == "sin terminar"
    assert mj._passes(day(*[[(500.0, 1.0, 500.0)]] * 3), 0, 1, eod["eval"]) == 3
    slow = [(1 + 10 * i, [(300.0, 1.0, 300.0)]) for i in range(5)]             # $600 every ten days
    assert mj._passes(slow, 0, 1, eod["eval"]) == -1 and mj._passes(slow, 0, 1, free["eval"]) == 5
    big = day([(1500.0, 1.0, 1500.0)], [(500.0, 1.0, 500.0)], [(800.0, 1.0, 800.0)])  # $3,000 in a day is too much of it
    assert mj._passes(big, 0, 1, eod["eval"]) == 1 and mj._passes(big, 0, 1, free["eval"]) == 3
    # 1 of the month and 2 of the month: two days of waiting
    df = pd.DataFrame({"day": ["2026-01-05", "2026-01-06"] * 1, "pts": 150.0, "worst": 1.0, "best": 150.0})
    got = mj.accounts(df, sizes=(1,))[-1]["sizes"][0]
    assert got["paid"] == 1.0 and got["wait"] == 2 and got["passed"] is None


def test_both_in_one_account(tmp_path):
    df = _market(days=70, seed=7)
    ready = trend.sessions(df)
    row = {"approved": True, "minute": 640, "direction": "LONG", "pnl_pts": 31.25, "risk_pts": 20.0, "mfe_r": 2.0, "mae_r": -0.5}
    _saved(tmp_path, [{**row, "date": str(d.date())} for d in df.index.normalize().unique()])
    f = mj.fvg_run(tmp_path)[2]
    assert (f["best"] == 40).all() and (f["worst"] == 11.25).all() and (f["pts"] == 30).all()
    h = mj.by_hand(df, ready, f)
    assert [a["who"] for a in h["accounts"]] == ["TENDENCIA con stop"] * 4 + ["FVG 15 VWAP"] * 4 + ["Los dos en la misma cuenta"] * 4
    only = next(a for a in h["accounts"] if a["who"] == "FVG 15 VWAP" and "Instant" in a["name"])["sizes"]
    assert only[0]["paid"] == 1.0 and only[0]["wait"] > only[-1]["wait"]        # +$60 a day with 1 MNQ
