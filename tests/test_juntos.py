"""Set ups 10 and 30 followed as one: the added record (runtime/juntos.py)."""
from types import SimpleNamespace as NS

import pandas as pd
import pytest

from signal_engine.paper.models import ExitReason, TradeStatus
from signal_engine.paper.tracker import PaperTradeTracker
from signal_engine.runtime import juntos
from signal_engine.runtime.engine import BotRuntime
from signal_engine.runtime.shadows import load_specs

SPECS = {s.setup: s for s in load_specs("ghost")}


def _tracker(trades, store=None):
    tr = PaperTradeTracker(store_dir=store)
    for i, (when, pts) in enumerate(trades):
        t0 = pd.Timestamp(when, tz="America/New_York")
        t = tr.open_trade(signal_id=f"{when}-{i}", instrument="NQ", direction="LONG", setup="x", entry=100.0,
                          stop=0.0, take_profits=[], opened_at=t0)
        tr._close(t, t0 + pd.Timedelta(hours=1), 100.0 + pts, ExitReason.EOD, TradeStatus.CLOSED)
        tr._reconcile()
    return tr


def _runtime():
    ten = _tracker([("2026-12-24 10:00", 500), ("2026-12-28 10:00", 30), ("2026-12-29 14:00", -20)])
    thirty = _tracker([("2026-12-29 10:00", 50)])
    other = _tracker([("2026-12-29 10:00", 999)])
    return NS(shadows=[(SPECS[n], NS(paper_tracker=t)) for n, t in ((10, ten), (29, other), (30, thirty))])


def test_it_adds_only_its_two_set_ups_since_the_start():
    rt = _runtime()
    c = juntos.card(rt, 10.0, 5.0, "5 MNQ", pd.Timestamp("2026-12-29").date())
    assert c["setups"] == [10, 30] and c["n"] == 3 and c["won"] == 2
    assert c["usd"] == pytest.approx(300 + 500 - 200 - 15) and c["today"] == pytest.approx(500 - 200 - 10)
    assert c["dd"] == pytest.approx(205) and [e["usd"] for e in c["each"]] == [90.0, 495.0]
    assert juntos.line(rt, 30, 10.0, 5.0) == "Juntos (10 + 30): 3 trades · 67 % · +$585"
    assert juntos.line(rt, 29, 10.0, 5.0) is None


def test_a_set_up_switched_off_still_counts(tmp_path):
    _tracker([("2026-12-29 10:00", 50)], tmp_path / "ghost" / SPECS[30].id / "paper")
    c = juntos.card(NS(shadows=[]), 10.0, 5.0, "5 MNQ", pd.Timestamp("2026-12-30").date(), tmp_path)
    assert c["n"] == 1 and c["usd"] == 495.0 and c["today"] == 0


def test_their_messages_carry_the_added_record():
    rt, sent = _runtime(), []
    rt.delay = None
    rt.output_dispatcher = NS(publish_note=lambda **k: sent.append(k["text"]))
    rt._point_values, rt._shadow_chart = (lambda s: {"5 MNQ": 10.0}), (lambda *a: None)
    for spec, srt in rt.shadows:
        srt._point_values = rt._point_values
        BotRuntime._shadow_alert(rt, spec, srt, "close", srt.paper_tracker.closed_trades[-1])
    assert ["Juntos (10 + 30): 3 trades" in t for t in sent] == [True, False, True]
    assert "Set up 30: 1 trade" in sent[2]                       # and its own, apart
