"""Short and closed days: no trade from 12:00, flat at 12:55, a warning at 8:00."""
from datetime import date

import pandas as pd
import pytest

from signal_engine.data.holidays import entries_over, is_short, must_be_flat, notice, special, special_days
from signal_engine.output import briefing
from signal_engine.runtime.engine import eod_due

ET = lambda s: pd.Timestamp(s, tz="America/New_York")  # noqa: E731


@pytest.mark.parametrize("day,stop", [
    ("2026-01-19", "13:00"), ("2026-02-16", "13:00"), ("2026-05-25", "13:00"), ("2026-06-19", "13:00"),
    ("2026-07-03", "13:00"), ("2026-09-07", "13:00"), ("2026-11-26", "13:00"), ("2026-11-27", "13:15"),
    ("2026-12-24", "13:15"), ("2025-07-03", "13:15"), ("2025-07-04", "13:00"), ("2027-01-18", "13:00"),
    ("2026-04-03", None), ("2026-12-25", None), ("2027-12-24", None), ("2026-01-01", None), ("2023-01-02", None)])
def test_the_calendar(day, stop):
    assert special(date.fromisoformat(day))[0] == stop


def test_normal_days_stay_normal():
    for d in ("2026-12-23", "2026-12-28", "2021-12-31", "2019-06-19", "2026-11-25"):
        assert special(date.fromisoformat(d)) is None
        assert not entries_over(ET(d + " 12:30")) and not must_be_flat(ET(d + " 13:00"))
    assert all(9 <= len(special_days(y)) <= 13 for y in range(2010, 2035))


def test_the_clock_of_a_short_day():
    d = "2026-12-24 "
    assert not entries_over(ET(d + "11:59")) and entries_over(ET(d + "12:00"))
    assert not eod_due("RTH", ET(d + "12:54"), "16:55") and eod_due("RTH", ET(d + "12:55"), "16:55")
    # the night before and the reopen after are normal sessions
    assert not entries_over(ET("2026-11-26 18:30")) and not must_be_flat(ET("2026-11-26 18:30"))
    assert not eod_due("RTH", ET("2026-12-23 12:55"), "16:55")


def test_the_morning_warning_goes_out_once(tmp_path):
    st = tmp_path / "h.json"
    assert briefing.holiday_due(ET("2026-12-24 07:59"), st) is None
    title, text = briefing.holiday_due(ET("2026-12-24 08:00"), st)
    assert "Nochebuena" in title and "13:15" in text and "12:00" in text
    briefing.mark_sent(ET("2026-12-24 08:00"), st)
    assert briefing.holiday_due(ET("2026-12-24 08:05"), st) is None
    assert "cerrado" in briefing.holiday_due(ET("2026-12-25 08:00"), st)[0]
    assert notice(date(2026, 12, 23)) is None and is_short(date(2026, 12, 24))
    assert not briefing.due(ET("2026-12-25 09:05"), st)          # closed: no plan either


def test_the_runtime_sends_it(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from signal_engine.runtime.engine import BotRuntime
    monkeypatch.setattr(briefing, "HOLIDAY_STATE", tmp_path / "h.json")
    sent = []
    rt = SimpleNamespace(output_dispatcher=SimpleNamespace(publish_note=lambda **k: sent.append(k)))
    now = ET("2026-11-27 08:10").tz_convert("UTC")
    assert BotRuntime.maybe_send_holiday(rt, now) and not BotRuntime.maybe_send_holiday(rt, now)
    assert len(sent) == 1 and "13:15" in sent[0]["text"]
