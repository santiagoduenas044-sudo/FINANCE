"""When does a set up win? One backtest cut by the hour of entry, the weekday,
the side, how much the market was moving, and what other targets would have
given on the same entries; each one in total and year by year.

It reads what a run saves next to its JSON (<run>.shadow.csv, one row per
signal). Everything is in dollars of the run's position, costs included.
"""
from __future__ import annotations

import functools
import logging
import re
from pathlib import Path

import numpy as np
import pandas as pd

log = logging.getLogger(__name__)
DAYS = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")
MOVES = ("Poco", "Medio", "Mucho")
PLAN = "Plan"
CUTS = {"hora": "Hora", "dia": "Día", "lado": "Lado", "movimiento": "Movimiento",
        "salida": "Cómo salen", "objetivo": "Objetivo", "stop": "Stop", "manejo": "Mover el stop"}
ENDS = ("Objetivo", "Asegurado", "Cierre", "Stop")
# the stop rules every run already tried on the same entries (audit_real_data.STOP_POLICIES)
RULES = {"sin BE ni trailing": "Fijo", "BE al ir ½ stop a favor": "Entr. ½", "BE al ir 1 stop a favor": "Entr. 1",
         "BE+2 pts al 50% del camino": "Mitad", "trailing a 1 stop, desde +1 stop": "Sigue 1",
         "trailing a ½ stop, desde +1.5 stop": "Sigue ½"}
QQQ = Path(__file__).resolve().parents[2] / "market_data" / "daily" / "QQQ.csv"


def _table(year, bucket, usd, cols=None) -> dict:
    """{"cols", "all": {bucket: [usd, trades]}, "years": {year: {bucket: [usd, trades]}}}"""
    df = pd.DataFrame({"y": np.asarray(year), "b": np.asarray(bucket, dtype=object), "v": np.asarray(usd, float)})
    df = df[df["b"].notna() & df["v"].notna() & df["y"].notna()]
    cell = lambda g: [float(g.sum()), int(len(g))]                    # noqa: E731
    years: dict = {}
    for (y, b), g in df.groupby(["y", "b"])["v"]:
        years.setdefault(str(int(y)), {})[b] = cell(g)
    every = {b: cell(g) for b, g in df.groupby("b")["v"]}
    return {"cols": [c for c in (cols or sorted(every)) if c in every], "all": every, "years": years}


def _price(rows: pd.DataFrame, qqq: Path) -> pd.Series | None:
    """The index's level at each entry, to compare candles of 2020 and 2026.
    Runs from before 25-dic-2026 did not save it: QQQ's daily close before the
    entry does the same job (only the proportions matter)."""
    if "precio" in rows and rows["precio"].notna().all():
        return rows["precio"].astype(float)
    try:
        c = pd.read_csv(qqq, index_col=0, parse_dates=True)["close"].sort_index()
    except (OSError, KeyError, ValueError):
        return None
    at = c.index.searchsorted(pd.to_datetime(rows["date"])) - 1
    if len(c) == 0 or (at < 0).any() or (pd.to_datetime(rows["date"]).max() - c.index[-1]).days > 10:
        return None
    return pd.Series(c.to_numpy()[at], index=rows.index)


def cuts(run: dict, csv: Path | None, qqq: Path = QQQ) -> dict:
    """{cut: table} of a saved run; "years" is None when only the total exists."""
    pv = (run.get("meta") or {}).get("point_value") or 1.0
    out = {"hora": {"all": {f"{int(h[:2])}h": [s["pts"] * pv, s.get("n")]
                            for h, s in (run.get("by_hour") or {}).items() if s}, "years": None}}
    out["hora"]["cols"] = list(out["hora"]["all"])
    try:
        rows = pd.read_csv(csv) if csv is not None else None
        rows = rows[rows["approved"].astype(str) == "True"] if rows is not None else None
    except (OSError, KeyError, ValueError):
        rows = None
    if rows is None or rows.empty:
        return out
    cost = rows["cost_pts"] if "cost_pts" in rows else (run.get("meta") or {}).get("cost_points") or 0.0
    for cut, make in _MAKERS.items():
        # a run of an older version may lack a column: that view is left out,
        # it never takes the others (or the whole PDF) with it
        try:
            t = make(rows, (rows["pnl_pts"] - cost) * pv, cost, pv, qqq)
        except (KeyError, ValueError, TypeError) as exc:
            log.warning("cuándo ganan: sin %s (%s)", cut, exc)
            continue
        if t and t["all"]:
            out[cut] = t
    return out


def _by_hour(rows, usd, *_):
    hours = rows["hour"].astype(int)
    return _table(rows["year"], hours.map(lambda h: f"{h}h"), usd, [f"{h}h" for h in sorted(hours.unique())])


def _by_day(rows, usd, *_):
    return _table(rows["year"], rows["weekday"].astype(int).map(lambda d: DAYS[d]), usd, DAYS)


def _by_side(rows, usd, *_):
    return _table(rows["year"], rows["direction"].map({"LONG": "Compras", "SHORT": "Ventas"}), usd, ("Compras", "Ventas"))


def _by_move(rows, usd, _cost, _pv, qqq):
    px = _price(rows, qqq)
    if px is None or len(rows) < 30:
        return None
    # the stop follows the last 15-minute candles, so stop / price = how much
    # the market was moving; three groups of the same size (by rank: many equal
    # stops, as with the 10-point floor of the old years, are no problem)
    third = (((rows["risk_pts"] / px).rank(method="first") - 1) * 3 // len(rows)).astype(int)
    return _table(rows["year"], third.map(lambda i: MOVES[i]), usd, MOVES)


def _against_plan(rows, usd, cost, pv, prefix, others=None):
    """The plan next to other ways to run the same entries (columns `prefix`k)."""
    if others is None:
        cols = sorted((c for c in rows if re.fullmatch(prefix + r"[\d.]+", c)), key=lambda c: float(c[len(prefix):]))
        others = [(f"{c[len(prefix):]}×", rows[c]) for c in cols]
    if not others:
        return None
    parts = [(PLAN, usd), *((n, (v - cost) * pv) for n, v in others)]
    return _table(np.tile(rows["year"], len(parts)), np.repeat([n for n, _ in parts], len(rows)),
                  np.concatenate([v for _, v in parts]), [n for n, _ in parts])


def _by_target(rows, usd, cost, pv, _qqq):
    return _against_plan(rows, usd, cost, pv, "tp:")


def _by_stop(rows, usd, cost, pv, _qqq):
    return _against_plan(rows, usd, cost, pv, "sl:")


def _by_rule(rows, usd, cost, pv, _qqq):
    txt, others = rows["policy_pnl"].astype(str), []
    for key, name in RULES.items():
        v = pd.to_numeric(txt.str.extract("'" + re.escape(key) + r"': (?:np\.float64\()?(-?[\d.]+(?:e-?\d+)?)")[0])
        if v.notna().any():
            others.append((name, v))
    return _against_plan(rows, usd, cost, pv, "", others)


def _by_end(rows, usd, _cost, pv, _qqq):
    """How the trades ended, in dollars; "nota" = what happened inside them."""
    stop = rows["exit"] == "STOP"
    full = stop & (rows["pnl_pts"] < -0.5 * rows["risk_pts"])
    end = pd.Series("Cierre", index=rows.index).mask(rows["exit"].isin(["TP1", "TP2"]), "Objetivo") \
        .mask(stop, "Asegurado").mask(full, "Stop")
    t = _table(rows["year"], end, usd, ENDS)
    if "mfe_r" in rows and full.any():
        lost, open_ = rows[full], rows[(end == "Cierre")]
        t["nota"] = {"stops": int(full.sum()), "medio": float((lost["mfe_r"] >= 0.5).mean()),
                     "uno": float((lost["mfe_r"] >= 1).mean()),
                     "luego": float((lost["luego_tp"].astype(str) == "True").mean()),
                     "cierres": len(open_), "mejor": float((open_["mfe_r"] * open_["risk_pts"]).mean() * pv) if len(open_) else None,
                     "quedo": float(usd[end == "Cierre"].mean()) if len(open_) else None}
    return t


_MAKERS = {"hora": _by_hour, "dia": _by_day, "lado": _by_side, "movimiento": _by_move,
           "salida": _by_end, "objetivo": _by_target, "stop": _by_stop, "manejo": _by_rule}


@functools.lru_cache(maxsize=64)
def _cached(csv: str, _mtime: float, key: str, _load) -> dict:
    return cuts(_load(), Path(csv))


def saved_cuts(manager, run_id: str, run: dict) -> dict:
    """`cuts` of a run of the BacktestManager, read once."""
    f = manager.dir / f"{run_id}.shadow.csv"
    if not f.exists():
        return cuts(run, None)
    return _cached(str(f), f.stat().st_mtime, run_id, _Run(run_id, run))


class _Run:
    """A run that hashes by its id (for the cache above)."""

    def __init__(self, run_id, run):
        self.id, self.run = run_id, run

    def __call__(self):
        return self.run

    def __hash__(self):
        return hash(self.id)

    def __eq__(self, other):
        return isinstance(other, _Run) and other.id == self.id
