"""How late the alerts are, for someone who places the orders by hand.

Two things, both only measured:
  * every new 1-minute candle of the day session: how long after it closed the
    bot saw it (Yahoo's prices come late);
  * every entry and exit alert: the price in the message against the market's
    price one minute after it was sent, which is when a hand could be in. That
    price is known later, when those candles arrive.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np
import pandas as pd

NY = "America/New_York"
DAYS, ALERTS = 15, 60                 # what is kept
HAND = pd.Timedelta(minutes=1)        # reading the message and placing the order
log = logging.getLogger(__name__)


def _ny(ts) -> pd.Timestamp:
    t = pd.Timestamp(ts)
    return t.tz_localize(NY) if t.tzinfo is None else t.tz_convert(NY)


class DelayLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._last = None
        try:
            d = json.loads(self.path.read_text())
        except (OSError, ValueError):
            d = {}
        self.days: dict[str, list[int]] = d.get("days") or {}       # seconds, one per candle
        self.alerts: list[dict] = d.get("alerts") or []

    def _save(self) -> None:
        self.days = dict(sorted(self.days.items())[-DAYS:])
        self.alerts = self.alerts[-ALERTS:]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"days": self.days, "alerts": self.alerts}))
            tmp.replace(self.path)
        except OSError:
            pass

    def see(self, bars: pd.DataFrame, now) -> None:
        """Called when a new 1-minute candle shows up. Never raises."""
        try:
            last, now = _ny(bars.index[-1]), _ny(now)
            before, self._last = self._last, last
            changed = self._resolve(bars, last)
            # the first one after starting may be old (the market was closed)
            if before is not None and last > before and "09:31" <= last.strftime("%H:%M") <= "16:00":
                self.days.setdefault(str(last.date()), []).append(max(0, round((now - last).total_seconds())))
                changed = True
            if changed:
                self._save()
        except Exception as exc:  # noqa: BLE001 - measuring never stops the bot
            log.warning("delay not measured (%s)", type(exc).__name__)

    def alert(self, setup, label: str, kind: str, trade, now) -> int | None:
        """An entry or exit message is going out; returns how late, in seconds."""
        try:
            opening = kind == "open"
            at, now = _ny(trade.opened_at if opening else trade.closed_at), _ny(now)
            late = max(0, round((now - at).total_seconds()))
            self.alerts.append({"setup": setup, "label": label, "kind": kind, "long": trade.direction == "LONG",
                                "at": at.isoformat(), "sent": now.isoformat(), "late": late,
                                "price": float(trade.entry if opening else trade.exit_price), "then": None, "cost": None})
            self._save()
            return late
        except Exception as exc:  # noqa: BLE001
            log.warning("alert delay not measured (%s)", type(exc).__name__)
            return None

    def _resolve(self, bars: pd.DataFrame, last: pd.Timestamp) -> bool:
        done = False
        for a in self.alerts:
            due = pd.Timestamp(a["sent"]) + HAND
            if a["then"] is not None or last < due:
                continue
            i = int(bars.index.searchsorted(due if bars.index.tz is not None else due.tz_localize(None)))
            if i >= len(bars) or _ny(bars.index[i]) - due > pd.Timedelta(minutes=5):
                continue                                       # the market had closed
            a["then"] = float(bars["close"].iloc[i])
            # worse = bought higher or sold lower than the message said
            buys = a["long"] == (a["kind"] == "open")
            a["cost"] = round((a["then"] - a["price"]) * (1 if buys else -1), 2)
            done = True
        return done

    def summary(self) -> dict:
        secs = [s for v in self.days.values() for s in v]
        known = [a["cost"] for a in self.alerts if a["cost"] is not None]
        return {"n": len(secs), "typical": float(np.median(secs)) if secs else None,
                "bad": float(np.percentile(secs, 95)) if secs else None,
                "days": [{"day": d, "typical": float(np.median(v)), "n": len(v)} for d, v in sorted(self.days.items())],
                "alerts": self.alerts[::-1][:20], "known": len(known),
                "cost": round(float(np.mean(known)), 2) if known else None}
