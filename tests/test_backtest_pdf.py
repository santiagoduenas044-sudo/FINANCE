"""The backtests as a PDF (signal_engine/output/backtest_pdf.py)."""
import json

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
    for q in ("", "?run=x1"):
        r = c.get("/api/backtest/pdf" + q)
        assert r.status_code == 200 and r.content.startswith(b"%PDF")
        assert "attachment" in r.headers["content-disposition"]
    assert c.get("/api/backtest/pdf?run=nope").status_code == 404
    rows = c.get("/api/backtest/hours").json()["rows"]
    assert [x["label"] for x in rows] == ["Set up 1", "Set up 5"] and rows[0]["years"] is None


def test_hours_by_year_need_the_entry_time():
    from signal_engine.output.backtest_pdf import hours_of
    r = _run([10, -5, -20, 30])
    assert hours_of(r)["years"] is None and hours_of(r)["all"] == {11: [150.0, None]}
    ins = ["2024-03-01T10:15:00-05:00", "2024-07-01T14:15:00+00:00", "2024-08-01T13:00:00-04:00", "2025-03-03T10:45:00-05:00"]
    for e, t in zip(r["equity"], ins):
        e["in"] = t
    assert hours_of(r)["years"] == {2024: {10: [50.0, 2], 13: [-200.0, 1]}, 2025: {10: [300.0, 1]}}
    assert build_backtest_pdf([r, _run([1, 2], "Set up 5 · X")]).startswith(b"%PDF")
