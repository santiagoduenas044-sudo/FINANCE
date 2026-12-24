"""Swing alerts in stocks (signal_engine/swing.py)."""
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from signal_engine.api.app import create_app
from signal_engine.output.dispatcher import OutputEvent
from signal_engine.output.webpush import category_of
from signal_engine.runtime.engine import BotRuntime
from signal_engine.swing import SwingBot, _portafolio, closes_at, headlines, last_session

ET = lambda s: pd.Timestamp(s, tz="America/New_York")  # noqa: E731


def _daily(end="2026-12-23", signal=True):
    """A long uptrend, a pullback to the 20-day average and a bounce on the last day."""
    idx = pd.bdate_range(end=end, periods=320)
    c = 100 * 1.0015 ** np.arange(320)
    if signal:
        c[-4:-1] *= [.985, .975, .97]
        c[-1] *= .995
    df = pd.DataFrame({"open": c * .999, "high": c * 1.004, "low": c * .996, "close": c}, index=idx)
    return df


def _five(day, rows):
    i = pd.date_range(ET(day + " 09:30"), periods=len(rows), freq="5min")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=i, dtype=float)


def _bot(tmp_path, bars=None, tickers=("AAA",)):
    return SwingBot(tmp_path / "swing.json", bars=bars, news=lambda t: ["Una noticia"],
                    load=lambda names: {**{n: _daily(signal=False) for n in names}, **{t: _daily() for t in tickers}})


def _titles(bot):
    return [m["title"] for m in bot.drain()]


def test_the_clock():
    assert closes_at(ET("2026-12-23")) == "16:00" and closes_at(ET("2026-12-24")) == "13:00"
    assert closes_at(ET("2027-01-18")) is None                    # futures open, stocks closed
    assert str(last_session(ET("2026-12-23 16:19"))) == "2026-12-22"
    assert str(last_session(ET("2026-12-23 16:20"))) == "2026-12-23"
    assert str(last_session(ET("2026-12-27 12:00"))) == "2026-12-24"


def test_when_it_works(tmp_path):
    b = _bot(tmp_path)
    assert b.job(ET("2026-12-23 16:30")) == "scan" and b.job(ET("2026-12-23 09:25")) is None
    b.state["scanned"] = "2026-12-23"
    assert b.job(ET("2026-12-23 20:00")) is None and b.job(ET("2026-12-24 10:00")) is None
    b.state["pending"] = [{}]
    assert b.job(ET("2026-12-24 09:34")) is None and b.job(ET("2026-12-24 09:35")) == "check"
    b.state["checked"] = ET("2026-12-24 09:35").isoformat()
    assert b.job(ET("2026-12-24 09:40")) is None and b.job(ET("2026-12-24 09:45")) == "check"
    b.set(on=False)
    assert b.job(ET("2026-12-24 09:45")) is None


def test_from_the_alert_to_the_sale(tmp_path):
    feed = {}
    b = _bot(tmp_path, bars=lambda t: feed["x"])
    b.scan(ET("2026-12-23 16:30"))
    p, = b.state["pending"]
    msg, = b.drain()
    assert p["ticker"] == "AAA" and p["kind"] == "retroceso" and "AAA" in msg["title"] and "Una noticia" in msg["text"]
    assert p["stop"] < p["close"] < p["target"]
    o = p["close"] * 1.01
    feed["x"] = _five("2026-12-24", [[o, o * 1.001, o * .999, o]])
    b.check(ET("2026-12-24 09:36"))
    t, = b.state["open"]
    assert not b.state["pending"] and t["entry"] == pytest.approx(o, rel=.001) and t["usd"] == 30
    assert t["target"] - t["entry"] == pytest.approx(2 * (t["entry"] - t["stop"]))
    assert _titles(b)[0].startswith("🟢")
    b = SwingBot(b.path, bars=lambda k: feed["x"])                # a restart keeps everything
    hi = t["target"] * 1.001
    feed["x"] = _five("2026-12-24", [[o, o, o * .999, o], [o, hi, o, hi]])
    b.check(ET("2026-12-24 09:46"))
    done, = b.state["closed"]
    assert not b.state["open"] and done["why"] == "objetivo"
    assert done["pnl"] == pytest.approx(30 * (done["exit"] / done["entry"] - 1)) and done["pnl"] > 0
    assert _titles(b)[0].startswith("✅ Vende") and b.view()["total"] == pytest.approx(done["pnl"])


def _open(b, day="2026-12-24", **k):
    t = {"ticker": "AAA", "kind": "retroceso", "in": ET(day + " 09:30").isoformat(), "entry": 100.0, "stop": 95.0,
         "target": 110.0, "usd": 30.0, "days": 20, "seen": None, "last": 100.0, **k}
    b.state["open"].append(t)
    return t


def test_stop_gap_split_and_time(tmp_path):
    b = _bot(tmp_path, bars=lambda t: _five("2026-12-28", [[90, 91, 89, 90]]))
    _open(b)
    b.check(ET("2026-12-28 09:36"))
    assert b.state["closed"][0]["exit"] == pytest.approx(90, rel=.001)      # opened under the stop: at the open
    b = _bot(tmp_path / "2", bars=lambda t: _five("2026-12-28", [[10, 10.1, 9.9, 10]]))
    _open(b)
    b.check(ET("2026-12-28 09:36"))
    b.check(ET("2026-12-28 09:46"))
    assert len(b.state["open"]) == 1 and [x[0] for x in _titles(b)] == ["⚠"]  # a split is not a loss, said once
    b = _bot(tmp_path / "3", bars=lambda t: _five("2027-01-05", [[101, 102, 100, 101]]))
    _open(b, days=7)                                              # 28 29 30 31 Dec, 4 5 6 Jan
    b.check(ET("2027-01-05 15:50"))
    assert b.state["open"]
    b.check(ET("2027-01-06 15:44"))
    assert b.state["open"]
    b.check(ET("2027-01-06 15:46"))
    assert b.state["closed"][0]["why"] == "tiempo"


def test_never_more_than_three_and_no_old_signals(tmp_path):
    b = _bot(tmp_path, tickers=("AAA", "BBB", "CCC", "DDD"), bars=lambda t: _five("2026-12-28", [[100, 101, 99, 100]]))
    b.scan(ET("2026-12-23 17:00"))
    assert len(b.state["pending"]) == 3
    b.check(ET("2026-12-28 09:40"))                              # the 24th was missed
    assert not b.state["pending"] and not b.state["open"]
    for _ in range(3):
        _open(b)
    b._load = None                                                # would go to the internet
    b.scan(ET("2026-12-23 17:00"))
    assert b.state["pending"] == [] and b.state["scanned"] == "2026-12-23"


def test_late_candles_are_tried_again(tmp_path):
    b = SwingBot(tmp_path / "s.json", load=lambda n: {k: _daily("2026-12-22") for k in n})
    now = ET("2026-12-23 16:30")
    b.run("scan", now)
    assert b.error and b.state["scanned"] is None and b.job(now) is None
    assert b.job(now + pd.Timedelta(minutes=11)) == "scan"


def test_same_choice_as_the_test():
    P = _portafolio()
    data = {"AAA": _daily(), "QQQ": _daily(signal=False)}
    sig = {t: P.signals(d) for t, d in data.items()}
    day = data["AAA"].index[-1]
    assert [c[0] for c in P.candidates(sig, day)] == ["AAA"] and P.candidates(sig, day, {"AAA"}) == []


def test_headlines_cannot_ping_or_link(monkeypatch):
    import signal_engine.swing as sw
    monkeypatch.setattr(sw, "_get", lambda u: {"news": [{"title": "@everyone **Buy** [x](https://bad.io/a) now"}]})
    t, = headlines("AAA")
    assert not set("@*[]()") & set(t) and "http" not in t


def test_messages_and_page(tmp_path):
    b, sent = _bot(tmp_path), []
    b.tick = lambda now=None: None
    b._say("🟡 x", "y", 1)
    rt = SimpleNamespace(swing=b, output_dispatcher=SimpleNamespace(publish_note=lambda **k: sent.append(k)))
    assert BotRuntime.maybe_swing(rt) == 1 and BotRuntime.maybe_swing(rt) == 0
    ev = OutputEvent.from_note(sent[0]["title"], sent[0]["text"], sent[0]["color"], sent[0]["key"], None)
    assert category_of(ev) == "trades"
    assert TestClient(create_app(None)).get("/api/swing").status_code == 404


def test_deposits_of_any_size_grow_the_trades(tmp_path):
    feed = {"x": _five("2026-12-24", [[100, 100.1, 99.9, 100]])}
    b = _bot(tmp_path, bars=lambda t: feed["x"])
    for v in (20, 30, 50, 10):
        b.deposit(v)
    assert b.view()["put"] == 110 and b._size() == pytest.approx(110 / 3)
    b.scan(ET("2026-12-23 16:30"))
    b.state["pending"][0].update(low=95.0)
    b.check(ET("2026-12-24 09:36"))
    t, = b.state["open"]
    assert t["usd"] == pytest.approx(110 / 3) and b.state["cash"] == pytest.approx(220 / 3)
    assert b.view()["value"] == pytest.approx(110, abs=.05) and b._size() == pytest.approx(110 / 3)
    feed["x"] = _five("2026-12-28", [[120, 121, 119, 120]])       # far over the target
    b.check(ET("2026-12-28 09:36"))
    v = b.view()
    assert not v["open"] and v["cash"] == v["value"] == pytest.approx(110 + v["total"]) and v["total"] > 5
    b.deposit(-10)
    assert b.view()["put"] == 100
    for bad in (-10_000, 0, float("nan")):
        with pytest.raises(ValueError):
            b.deposit(bad)


def test_little_money_goes_to_one_trade_and_none_waits(tmp_path):
    b = _bot(tmp_path, tickers=("AAA", "BBB", "CCC"))
    b.deposit(20)
    b.scan(ET("2026-12-23 17:00"))
    assert len(b.state["pending"]) == 1 and b._size() == 20
    b.deposit(-15)
    b.scan(ET("2026-12-23 17:00"))
    assert not b.state["pending"] and b.job(ET("2026-12-23 18:00")) is None
    b.deposit(50)                                                 # new money: it looks again
    assert b.job(ET("2026-12-23 18:00")) == "scan"


def test_practice_trades_never_touch_the_account(tmp_path):
    b = _bot(tmp_path, bars=lambda t: _five("2026-12-28", [[90, 91, 89, 90]]))
    _open(b)
    b.deposit(60)
    b.check(ET("2026-12-28 09:36"))
    assert b.state["closed"][0]["pnl"] < 0 and b.view()["value"] == 60


def test_a_day_without_trades_says_so_and_the_test_button(tmp_path):
    b = _bot(tmp_path, tickers=(), bars=lambda t: _five("2026-12-24", [[600, 601, 599, 600.5]]))
    b.scan(ET("2026-12-23 16:30"))
    m, = b.drain()
    assert "no hay compra" in m["title"] and str(b.state["looked"]) in m["text"]
    b.test(ET("2026-12-23 18:00"))
    m, = b.drain()
    assert "QQQ $600.50" in m["text"] and b.job(ET("2026-12-23 18:00")) == "scan"
