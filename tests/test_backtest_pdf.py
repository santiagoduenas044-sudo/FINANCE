"""The backtests as a PDF (signal_engine/output/backtest_pdf.py)."""
import json
import time

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from signal_engine.api.app import create_app
from signal_engine.api.backtest import BacktestManager
from signal_engine.output.backtest_pdf import build_backtest_pdf, numbers, pick


def _run(pts, name="Set up 1 · FVG 15", start="2024-01-02", end="2025-12-30", engine=2):
    t = pd.date_range("2024-01-02 11:00", end="2025-12-29 11:00", periods=len(pts), tz="America/New_York")
    p = np.array(pts, float)
    lost = -p[p <= 0].sum()
    return {"meta": {"engine": engine, "symbol": "NQ", "strategy": name, "start": start, "end": end,
                     "point_value": 10.0, "position": "5 MNQ"},
            "total": {"n": len(p), "wr": float((p > 0).mean()), "pts": float(p.sum()),
                      "pf": float(p[p > 0].sum() / lost) if lost else float("inf")},
            "by_hour": {"11:00": {"pts": float(p.sum())}}, "exits": {"STOP": 1, "TP1": 2},
            "equity": [{"t": x.isoformat(), "cum_pts": float(c)} for x, c in zip(t, p.cumsum())]}


def test_numbers_are_the_run_in_dollars():
    s = numbers(_run([10, -5, -20, 30]))
    assert s["total"] == 150 and s["dd"] == -250 and s["losing"] == 2
    assert s["by_year"].sum() == pytest.approx(150) and len(s["by_month"]) == 24
    assert s["contracts"] == (5, "MNQ") and (s["name"], s["label"]) == ("FVG 15", "Set up 1")
    # the worst fall runs from the best moment before it to the bottom
    assert s["dd_from"] == s["when"][0] and s["dd_to"] == s["when"][2]
    # losing from the very first trade counts too
    assert numbers(_run([-10, -10]))["dd"] == -200


def test_pick_takes_the_newest_of_each_set_up_over_the_same_dates():
    def r(i, name, start="2020-01-02", engine=2):
        return {**_run([1, 2], name, start, engine=engine), "id": i}
    runs = [r("e", "B", "2020-01-01"), r("d", "A"), r("c", "A"), r("b", "C", "2025-01-02"), r("a", "D", engine=1)]
    assert pick(runs) == ["e", "d"]              # one day apart is the same period
    assert pick(runs[-1:]) == ["a"]              # only old ones: better than nothing
    assert pick([]) == []


@pytest.mark.parametrize("pts", [[5.0], [-5.0], [3.0, 3.0], [0.0, 0.0]])
def test_odd_runs_still_draw(pts):
    assert build_backtest_pdf([_run(pts, engine=1)]).startswith(b"%PDF")


def test_pdf_endpoint(tmp_path):
    mgr = BacktestManager(tmp_path)
    c = TestClient(create_app(None, backtests=mgr))
    assert c.get("/api/backtest/pdf").status_code == 404
    mgr.dir.mkdir(parents=True)
    (mgr.dir / "x1.json").write_text(json.dumps(_run([10, -5, 7])))
    (mgr.dir / "x2.json").write_text(json.dumps(_run([9, -5, 7], "Set up 5 · FVG 15 CALMA")))

    def get(q):
        for _ in range(300):
            st = c.get("/api/backtest/pdf/status" + q).json()
            if st["state"] != "working":
                break
            time.sleep(.1)
        assert st == {"state": "ready"}, st
        return c.get("/api/backtest/pdf" + q)
    assert c.get("/api/backtest/pdf?run=x1").status_code == 409          # nobody asked for it yet
    for q in ("", "?run=x1"):
        r = get(q)
        assert r.status_code == 200 and r.content.startswith(b"%PDF")
        assert "attachment" in r.headers["content-disposition"]
    assert "inline" in c.get("/api/backtest/pdf?run=x1&ver=1").headers["content-disposition"]
    assert c.get("/api/backtest/pdf/status?run=nope").status_code == 404
    old = len(list((mgr.dir / "pdf").glob("*.pdf")))
    _csv(mgr.dir / "x1.shadow.csv")
    d = c.get("/api/backtest/cuando?like=x2").json()
    by = {x["label"]: x["cuts"] for x in d["rows"]}
    assert set(by["Set up 1"]) == set(d["cuts"]) - {"salida", "stop", "manejo"} and by["Set up 5"]["hora"]["years"] is None
    assert get("?like=x1").status_code == 200 and len(list((mgr.dir / "pdf").glob("*.pdf"))) == old + 1   # new data, new file
    n = len(list((mgr.dir / "pdf").glob("*.log")))
    _csv(mgr.dir / "x2.shadow.csv")
    mgr._watch()                                                  # a queue that ended: its PDF starts on its own
    assert len(list((mgr.dir / "pdf").glob("*.log"))) == n + 1
    (mgr.dir / "x3.json").write_text(json.dumps({**_run([1]), "equity": []}))
    for _ in range(300):
        st = c.get("/api/backtest/pdf/status?run=x3").json()
        if st["state"] != "working":
            break
        time.sleep(.1)
    assert st["state"] == "failed" and "no tiene trades" in st["error"]



def _csv(path, n=60):
    d = pd.date_range("2024-01-02", periods=n, freq="7D")
    pd.DataFrame({"approved": [True] * (n - 1) + [False], "date": d.strftime("%Y-%m-%d"), "year": d.year, "hour": [10, 13] * (n // 2),
                  "weekday": d.dayofweek, "direction": ["LONG", "SHORT"] * (n // 2), "risk_pts": np.arange(n) + 20.0,
                  "precio": 20000.0, "pnl_pts": [11.0, -4.0] * (n // 2), "cost_pts": 1.0, "tp:1": 3.0, "tp:2.5": 5.0}).to_csv(path)


def test_when_it_wins_by_year(tmp_path):
    from signal_engine.output.cuando import cuts
    r = _run([10, -5])
    only = cuts(r, None)
    assert only["hora"]["all"] == {"11h": [50.0, None]} and only["hora"]["years"] is None and len(only) == 1
    _csv(tmp_path / "x.shadow.csv")
    c = cuts(r, tmp_path / "x.shadow.csv")
    assert c["hora"]["cols"] == ["10h", "13h"] and c["hora"]["all"] == {"10h": [3000.0, 30], "13h": [-1450.0, 29]}
    assert set(c["hora"]["years"]) == {"2024", "2025"} and c["lado"]["all"]["Ventas"][0] == -1450
    assert c["dia"]["cols"] == ["Mar"] and c["movimiento"]["cols"] == ["Poco", "Medio", "Mucho"]
    assert abs(c["movimiento"]["all"]["Poco"][1] - c["movimiento"]["all"]["Mucho"][1]) <= 1
    assert c["objetivo"]["cols"] == ["Plan", "1×", "2.5×"] and c["objetivo"]["all"]["2.5×"] == [59 * 40.0, 59]
    for t in c.values():                                      # the years add up to the total
        for b, v in t["all"].items():
            assert sum(y.get(b, [0])[0] for y in t["years"].values()) == pytest.approx(v[0])
    # a run without the price: QQQ's daily close does it, or nothing at all
    df = pd.read_csv(tmp_path / "x.shadow.csv").drop(columns="precio")
    df.to_csv(tmp_path / "y.csv")
    assert "movimiento" not in cuts(r, tmp_path / "y.csv", tmp_path / "none.csv")
    pd.DataFrame({"close": 400.0}, index=pd.bdate_range("2023-12-01", "2025-03-01")).to_csv(tmp_path / "q.csv")
    assert cuts(r, tmp_path / "y.csv", tmp_path / "q.csv")["movimiento"] == c["movimiento"]
    assert build_backtest_pdf([{**r, "cuts": c}, {**_run([1, 2], "Set up 5 · X"), "cuts": c}]).startswith(b"%PDF")


def test_the_period_of_the_chosen_run():
    def r(i, name, start, engine=2):
        return {**_run([1, 2], name, start, engine=engine), "id": i}
    runs = [r("a", "A", "2018-01-02"), r("b", "A", "2020-01-02"), r("c", "B", "2020-01-02")]
    assert pick(runs) == ["b", "c"] and pick(runs, "a") == ["a"] and pick(runs, "gone") == ["b", "c"]


def test_a_missing_or_flat_column_only_loses_its_view(tmp_path):
    from signal_engine.output.cuando import cuts
    r = _run([10, -5])
    _csv(tmp_path / "x.csv")
    df = pd.read_csv(tmp_path / "x.csv")
    df.assign(risk_pts=10.0).to_csv(tmp_path / "flat.csv")       # the 10-point floor of the old years
    m = cuts(r, tmp_path / "flat.csv")["movimiento"]
    assert [m["all"][k][1] for k in m["cols"]] == [20, 20, 19]
    df.drop(columns="hour").to_csv(tmp_path / "old.csv")
    c = cuts(r, tmp_path / "old.csv")
    assert c["hora"]["years"] is None and {"dia", "lado", "objetivo"} <= set(c)


def test_how_they_end_and_other_stops(tmp_path):
    from signal_engine.output.cuando import cuts
    r, n = _run([10, -5]), 40
    d = pd.date_range("2024-01-02", periods=n, freq="7D")
    pol = "{'config actual': 1.0, 'sin BE ni trailing': np.float64(-3.5), 'BE al ir ½ stop a favor': 6.0, 'BE al ir 1 stop a favor': 1.2e-05}"
    pd.DataFrame({"approved": True, "date": d.strftime("%Y-%m-%d"), "year": d.year, "hour": 10, "weekday": 1, "direction": "LONG",
                  "risk_pts": 20.0, "precio": 20000.0, "cost_pts": 1.0, "exit": ["TP2", "STOP", "STOP", "EOD"] * (n // 4),
                  "pnl_pts": [60.0, -20.0, 2.0, 11.0] * (n // 4), "policy_pnl": pol, "sl:0.5": 4.0, "sl:2": -1.0,
                  "mfe_r": [3.0, 0.6, 1.5, 1.0] * (n // 4), "luego_tp": [None, True, False, None] * (n // 4)}).to_csv(tmp_path / "x.csv")
    c = cuts(r, tmp_path / "x.csv")
    assert {k: v[1] for k, v in c["salida"]["all"].items()} == {"Objetivo": 10, "Stop": 10, "Asegurado": 10, "Cierre": 10}
    assert c["salida"]["all"]["Stop"][0] == -2100
    nota = c["salida"]["nota"]
    assert (nota["stops"], nota["medio"], nota["uno"], nota["luego"], nota["mejor"], nota["quedo"]) == (10, 1.0, 0.0, 1.0, 200.0, 100.0)
    assert c["stop"]["cols"] == ["Plan", "0.5×", "2×"] and c["stop"]["all"]["0.5×"] == [1200.0, 40]
    assert c["manejo"]["cols"] == ["Plan", "Fijo", "Entr. ½", "Entr. 1"]
    assert [round(c["manejo"]["all"][k][0]) for k in ("Fijo", "Entr. ½", "Entr. 1")] == [-1800, 2000, -400]
    run = {**r, "cuts": c}
    assert build_backtest_pdf([run]).startswith(b"%PDF") and build_backtest_pdf([run, {**_run([1, 2], "B"), "cuts": c}]).startswith(b"%PDF")
