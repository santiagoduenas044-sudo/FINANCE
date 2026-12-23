"""Dashboard backtest endpoints: options, validation, a real run, results."""
import json
import shutil
import time
from pathlib import Path

from fastapi.testclient import TestClient

from signal_engine.api.app import create_app
from signal_engine.api.backtest import BacktestManager

ROOT = Path(__file__).resolve().parents[1]


def _app(tmp_path, runtime=None):
    # a private "repo root": the real scripts/ + config, sample data as NQ
    (tmp_path / "market_data" / "ES").mkdir(parents=True)
    shutil.copy(ROOT / "tests" / "data_samples" / "ES" / "ESM26_1m.csv",
                tmp_path / "market_data" / "ES" / "SAMPLE_1m.csv")
    (tmp_path / "scripts").symlink_to(ROOT / "scripts")
    (tmp_path / "signal_engine").symlink_to(ROOT / "signal_engine")
    mgr = BacktestManager(tmp_path)
    return TestClient(create_app(runtime, backtests=mgr)), mgr


def test_backtest_runs_from_the_dashboard(tmp_path):
    client, mgr = _app(tmp_path)
    opts = client.get("/api/backtest/options").json()
    assert {"symbol": "ES", "data": "SAMPLE", "first": "2026-06-07", "last": "2026-06-10",
            "size_mb": opts["datasets"][0]["size_mb"]} == opts["datasets"][0]
    assert "zones" in opts["strategies"]

    bad = client.post("/api/backtest/run", json={"symbol": "ES", "data": "../x",
                                                  "start": "2026-06-10", "end": "2026-06-10"})
    assert bad.status_code == 400

    r = client.post("/api/backtest/run", json={"symbol": "ES", "data": "SAMPLE",
                                                "start": "2026-06-10", "end": "2026-06-10",
                                                "strategy": "zones_fijo"})
    assert r.status_code == 200 and r.json()["state"] == "running"
    deadline = time.time() + 240
    while mgr.running() and time.time() < deadline:
        time.sleep(1)
    st = client.get("/api/backtest/status").json()
    assert st["state"] == "done", st
    runs = client.get("/api/backtest/runs").json()["runs"]
    assert runs[0]["meta"]["symbol"] == "ES" and runs[0]["total"]["n"] >= 1
    full = client.get(f"/api/backtest/runs/{runs[0]['id']}").json()
    assert {"equity", "policies", "trades", "by_hour"} <= set(full)
    assert "3 en TP1 · 1 al final · 1 runner" in full["targets"]      # the runner split
    assert client.get("/api/backtest/runs/..%2Fetc").status_code == 404


def test_backtest_of_one_set_up_uses_its_own_rules(tmp_path):
    client, mgr = _app(tmp_path)
    sus = client.get("/api/backtest/options").json()["setups"]
    numbers = [s["setup"] for s in sus]
    assert numbers[0] == 1 and 20 in numbers and 5 in numbers
    assert 4 not in numbers                               # retired set ups are not offered

    bad = client.post("/api/backtest/run", json={"symbol": "ES", "data": "SAMPLE",
                                                  "start": "2026-06-10", "end": "2026-06-10",
                                                  "setup": 4})
    assert bad.status_code == 400

    r = client.post("/api/backtest/run", json={"symbol": "ES", "data": "SAMPLE",
                                                "start": "2026-06-10", "end": "2026-06-10",
                                                "setup": 20})
    assert r.status_code == 200 and r.json()["strategy"] == "Set up 20 · FVG 15 TIEMPO"
    assert "--setup" in mgr.jobs[0]["proc"].args and "20" in mgr.jobs[0]["proc"].args
    deadline = time.time() + 240
    while mgr.running() and time.time() < deadline:
        time.sleep(1)
    st = client.get("/api/backtest/status").json()
    assert st["state"] == "done", st
    meta = client.get("/api/backtest/runs").json()["runs"][0]["meta"]
    assert meta["strategy"] == "Set up 20 · FVG 15 TIEMPO" and meta["setup"] == 20


def test_set_up_rules_reach_the_replay():
    import importlib.util
    spec = importlib.util.spec_from_file_location("audit", ROOT / "scripts" / "audit_real_data.py")
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    s20 = audit.setup_spec(20)
    assert s20["strategy"] == "zones" and s20["overrides"]["ghost"]["time_exit_minutes"] == 90
    assert audit.setup_spec(1)["overrides"] is None


def test_all_set_ups_run_a_few_at_a_time(tmp_path):
    client, mgr = _app(tmp_path)
    sus = client.get("/api/backtest/options").json()["setups"]
    assert any(s["label"] == "Set up 22 · FVG 15 2.0" for s in sus)
    r = client.post("/api/backtest/run", json={"symbol": "ES", "data": "SAMPLE",
                                                "start": "2026-06-10", "end": "2026-06-10",
                                                "setup": "todos"})
    assert r.status_code == 200
    st = r.json()
    assert st["state"] == "running" and st["queue_total"] == len(sus)
    assert 1 <= len(st["active"]) <= mgr.slots()
    # another run is refused while the queue goes on
    again = client.post("/api/backtest/run", json={"symbol": "ES", "data": "SAMPLE",
                                                    "start": "2026-06-10", "end": "2026-06-10",
                                                    "setup": 1})
    assert again.status_code == 400
    deadline = time.time() + 600
    while (mgr.running() or mgr.queue) and time.time() < deadline:
        time.sleep(1)
    st = client.get("/api/backtest/status").json()
    assert st["state"] == "done" and st["queue_done"] == len(sus) and not st["queue_failed"], st
    names = {r["meta"]["strategy"] for r in client.get("/api/backtest/runs").json()["runs"]}
    assert names == {s["label"] for s in sus}
    # the Funding tab reads those same runs
    fo = client.get("/api/fondeo?cuenta=50K").json()
    assert fo["target"] == 3000 and not fo["old"]
    assert fo["days"] == 30 and fo["discount"] == 90
    assert all(r["best"]["contracts"] >= 1 and 0 <= r["best"]["pass_rate"] <= 1 for r in fo["rows"])
    assert client.get("/api/fondeo?cuenta=9K").status_code == 400
