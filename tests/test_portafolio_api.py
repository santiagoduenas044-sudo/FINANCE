"""Dashboard: COSECHA (the monthly portfolio) runs from its own page."""
import shutil
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from signal_engine.api.app import create_app
from signal_engine.api.backtest import BacktestManager

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from test_portafolio import _bars, pf  # noqa: E402


def test_portfolio_runs_from_the_dashboard(tmp_path):
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    (tmp_path / "signal_engine").symlink_to(ROOT / "signal_engine")
    daily = ROOT / "market_data" / "daily"
    # prices already "downloaded today" in a private copy of market_data/daily
    real = daily.exists()
    keep = tmp_path / "keep"
    if real:
        shutil.copytree(daily, keep)
    try:
        daily.mkdir(parents=True, exist_ok=True)
        for i, t in enumerate(pf.ETFS + pf.STOCKS + ("SMH",)):
            _bars(i, n=2600).rename_axis("date").to_csv(daily / f"{t}.csv")
        mgr = BacktestManager(tmp_path)
        (tmp_path / "market_data").symlink_to(ROOT / "market_data")
        client = TestClient(create_app(None, backtests=mgr))
        assert client.post("/api/portafolio/run?aporte=5").status_code == 400
        assert client.post("/api/portafolio/run?comparar=;rm").status_code == 400
        r = client.post("/api/portafolio/run?aporte=125&cortos=true&comparar=SMH")
        assert r.status_code == 200 and r.json()["state"] == "running"
        deadline = time.time() + 300
        while client.get("/api/portafolio/status").json()["state"] == "running" \
                and time.time() < deadline:
            time.sleep(1)
        st = client.get("/api/portafolio/status").json()
        assert st["state"] == "done", st["text"][-2000:]
        assert "solo QQQ cada mes" in st["text"] and "COSECHA (bot) + cortos" in st["text"]
        assert "solo SMH cada mes" in st["text"]
        # the same result as data, for the charts
        res = client.get("/api/portafolio/result").json()["result"]
        assert [p["title"] for p in res["periods"]][0] == "Todo" and len(res["periods"]) == 3
        full = res["periods"][0]
        names = [r["name"] for r in full["runs"]]
        assert "la misma lista, por igual" in names and "el bot, solo con ETFs" in names
        bot = full["runs"][0]
        assert abs(bot["curve"][-1][1] - bot["value"]) < 0.01
        for part in ("kinds", "years"):
            assert abs(sum(x["usd"] for x in full[part]) - full["usd"]) < 0.01
    finally:
        shutil.rmtree(daily)
        if real:
            shutil.copytree(keep, daily)
