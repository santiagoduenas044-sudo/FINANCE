"""Two set ups followed as one (`juntos:` in config/shadows.yaml): the same
Discord channel and one record that adds both. Each keeps its own rules and
its own record; this only reads them."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import yaml

NY = "America/New_York"
KEY = "juntos"                       # its channel's name in discord_channels.json


@dataclass(frozen=True)
class Joint:
    name: str
    setups: tuple[int, ...]
    since: str                       # trades opened before this day do not count

    @property
    def label(self) -> str:
        return "Juntos (" + " + ".join(str(n) for n in self.setups) + ")"


def joint(path: Path | None = None) -> Joint | None:
    from . import shadows as sh
    try:
        raw = (yaml.safe_load(Path(path or sh.SHADOWS_FILE).read_text()) or {}).get(KEY)
        return Joint(str(raw["name"]), tuple(int(n) for n in raw["setups"]), str(raw["since"])) if raw else None
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError):
        return None


def closed(runtime, j: Joint, base: Path | None = None) -> list:
    """Their closed trades since the start, in the order they closed. A set up
    that is switched off still counts what it already did."""
    from ..paper.tracker import PaperTradeTracker
    from . import shadows as sh
    running = {sp.setup: rt.paper_tracker for sp, rt in (getattr(runtime, "shadows", None) or [])}
    out = []
    for sp in sh.load_specs("ghost"):
        if sp.setup not in j.setups:
            continue
        tr = running.get(sp.setup)
        if tr is None:
            d = sh.store_dir("ghost", sp.id, base or sh.SHADOWS_DIR) / "paper"
            tr = PaperTradeTracker(store_dir=d) if d.exists() else None
        out += [(sp.setup, t) for t in (tr.closed_trades if tr is not None else [])
                if t.closed_at is not None and _day(t.opened_at) >= j.since]
    return sorted(out, key=lambda x: pd.Timestamp(x[1].closed_at).tz_convert(NY)
                  if pd.Timestamp(x[1].closed_at).tzinfo else pd.Timestamp(x[1].closed_at).tz_localize(NY))


def _day(ts) -> str:
    t = pd.Timestamp(ts)
    return str((t if t.tzinfo is None else t.tz_convert(NY)).date())


def line(runtime, setup: int | None, per_pt: float, fee: float) -> str | None:
    """'Juntos (10 + 30): 12 trades · 58 % · +$1,240' under their messages."""
    from ..output.trade_text import record_line
    j = joint()
    if j is None or setup not in j.setups or not per_pt:
        return None
    return record_line(j.label, [t.pnl_points for _, t in closed(runtime, j)], per_pt, fee)


def card(runtime, per_pt: float, fee: float, position: str, today, base: Path | None = None) -> dict | None:
    """The same record for the Bots tab, in dollars after commissions."""
    j = joint()
    if j is None:
        return None
    rows = [(n, _day(t.closed_at), t.pnl_points * per_pt - fee) for n, t in closed(runtime, j, base)]
    eq = peak = dd = 0.0
    for _, _, v in rows:
        eq += v
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return {"name": j.name, "setups": list(j.setups), "since": j.since, "position": position, "n": len(rows),
            "won": sum(v > 0 for *_, v in rows), "usd": round(eq, 2), "dd": round(dd, 2),
            "today": round(sum(v for _, d, v in rows if d == str(today)), 2),
            "each": [{"setup": n, "n": sum(r[0] == n for r in rows),
                      "usd": round(sum(v for m, _, v in rows if m == n), 2)} for n in j.setups]}
