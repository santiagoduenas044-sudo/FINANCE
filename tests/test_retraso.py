"""How late prices and alerts are (runtime/retraso.py)."""
import json
from types import SimpleNamespace as NS

import pandas as pd

from signal_engine.runtime.engine import BotRuntime
from signal_engine.runtime.retraso import DelayLog
from signal_engine.runtime.shadows import load_specs

T = lambda x: pd.Timestamp(f"2026-12-29 {x}", tz="America/New_York")          # noqa: E731


def _bars(a, z, px=100.0, step=1.0):
    i = pd.date_range(T(a), T(z), freq="1min")
    return pd.DataFrame({"close": [px + step * k for k in range(len(i))]}, index=i)


def test_delay_of_each_candle(tmp_path):
    d = DelayLog(tmp_path / "r.json")
    d.see(_bars("09:31", "10:00"), T("18:00"))                    # first look after starting: says nothing
    d.see(_bars("09:31", "10:01"), T("10:11").tz_convert("UTC"))
    d.see(_bars("09:31", "10:02"), T("10:12:30"))
    d.see(_bars("09:31", "10:02"), T("10:13"))                    # no new candle
    d.see(_bars("09:31", "18:30"), T("18:31"))                    # not the day session
    s = d.summary()
    assert d.days == {"2026-12-29": [600, 630]} and s["typical"] == 615 and s["n"] == 2
    assert DelayLog(tmp_path / "r.json").days == d.days


def test_price_when_the_hand_gets_there(tmp_path):
    d = DelayLog(tmp_path / "r.json")
    buy = NS(direction="LONG", opened_at=T("10:00"), closed_at=T("10:30"), entry=129.0, exit_price=159.0)
    sell = NS(direction="SHORT", opened_at=T("10:00"), closed_at=T("10:30"), entry=129.0, exit_price=159.0)
    assert d.alert(30, "x", "open", buy, T("10:10")) == 600
    d.alert(30, "x", "open", sell, T("10:10"))
    d.alert(30, "x", "close", buy, T("10:40"))
    d.see(_bars("09:31", "10:05"), T("10:15"))
    assert d.summary()["known"] == 0                              # those candles have not arrived
    d.see(_bars("09:31", "10:20"), T("10:30"))
    assert [a["then"] for a in d.alerts] == [140.0, 140.0, None]     # 10:11: the price goes up 1 a minute
    assert [a["cost"] for a in d.alerts[:2]] == [11.0, -11.0]        # the buyer pays more, the seller gets more
    d.see(_bars("09:31", "10:45"), T("10:55"))
    assert d.alerts[2]["cost"] == -11.0                           # sold higher than the message said
    assert d.summary()["cost"] == round((11 - 11 - 11) / 3, 2)
    json.dumps(d.summary())


def test_the_message_says_how_old_the_price_is(tmp_path):
    specs, sent = {s.setup: s for s in load_specs("ghost")}, []
    from signal_engine.paper.tracker import PaperTradeTracker
    tr = PaperTradeTracker()
    t = tr.open_trade(signal_id="a", instrument="NQ", direction="LONG", setup="x", entry=100.0, stop=99.0, take_profits=[103.0], opened_at=T("10:00"))
    t.context = {"trend": {"at": "10:00", "line": 99.5, "vwap": 99.0, "top": 99.5, "bottom": 98.0, "flat": "15:55"}}
    rt = NS(output_dispatcher=NS(publish_note=lambda **k: sent.append(k["text"])), shadows=[], delay=DelayLog(tmp_path / "r.json"),
            now_fn=lambda: T("10:11"), _point_values=lambda s: {"5 MNQ": 10.0}, _shadow_chart=lambda *a: None)
    for n in (30, 10):
        BotRuntime._shadow_alert(rt, specs[n], NS(_point_values=rt._point_values, paper_tracker=tr), "open", t)
    assert "Precio de hace 11 min" in sent[0] and "Precio de hace" not in sent[1] and len(rt.delay.alerts) == 2
