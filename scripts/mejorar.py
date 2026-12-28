"""TENDENCIA (Set up 29): does any change improve it, and does it mix well with
the FVG 15? Launched from Backtest > Mejorar, or:

    PYTHONPATH=. .venv/bin/python scripts/mejorar.py

Two questions, on the 1-minute data already downloaded, costs included:
  1. The same strategy with one change at a time (a fixed stop, one entry a
     day...). The list was written before seeing any result, and a change only
     counts if it is better in BOTH halves of the period.
  2. TENDENCIA next to the saved backtest of the best FVG 15 (Set up 10), day
     by day, with the same total of contracts.
Nothing here changes a running set up. Paper only.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from fondeo import ACCOUNTS, DAYS_TO_PASS, by_luck  # noqa: E402
from signal_engine import trend  # noqa: E402
from signal_engine.trend import Extra  # noqa: E402

START, SPLIT = "2018-01-01", "2023-01-01"
COST = 1.25                     # points per trade, as in every set up's backtest
MNQ = 2.0                       # dollars per point
SIZE = 5
APEX = "50K"
SURE = 0.95                     # 7 changes are tried: one of them always looks good
CHANGES = [
    ("Como está hoy", "Sin stop fijo.", Extra()),
    ("Stop 0.25 %", "Sale si va 0.25 % en contra.", Extra(stop=0.25)),
    ("Stop 0.5 %", "Sale si va 0.5 % en contra.", Extra(stop=0.5)),
    ("Stop 0.75 %", "Sale si va 0.75 % en contra.", Extra(stop=0.75)),
    ("Stop 1 %", "Sale si va 1 % en contra.", Extra(stop=1.0)),
    ("Stop a la entrada", "Cuando va 0.5 % a favor, ya no puede perder.", Extra(even=0.5)),
    ("Un trade por día", "Solo la primera entrada.", Extra(one=True)),
    ("Solo de 10 a 11", "La hora que más ganó. Se eligió mirando estos mismos años: desconfía.", Extra(last=659)),
]


# --------------------------------------------------------------------------- #
# measuring a list of trades: DataFrame(day, pts, worst), points of 1 contract
# --------------------------------------------------------------------------- #
def drop(usd) -> float:
    eq = np.cumsum(np.r_[0.0, np.asarray(usd, float)])
    return float((np.maximum.accumulate(eq) - eq).max())


def measure(df: pd.DataFrame, usd: str = "usd") -> dict:
    """`df` in the order the trades closed, with day (YYYY-MM-DD) and dollars."""
    v, year, month = df[usd].to_numpy(float), df["day"].str[:4], df["day"].str[:7]
    years = df[usd].groupby(year).sum()
    first = (df["day"] < SPLIT).to_numpy()
    net, dd = float(v.sum()), drop(v)
    lost = -v[v < 0].sum()
    return {"n": len(v), "net": net, "dd": dd, "wr": float((v > 0).mean()) if len(v) else 0.0,
            "pf": float(v[v > 0].sum() / lost) if lost else None, "ratio": net / dd if dd else None,
            "worst": float(v.min()) if len(v) else 0.0, "years": {y: float(x) for y, x in years.items()},
            "won": int((years > 0).sum()), "months": float((df[usd].groupby(month).sum() > 0).mean()) if len(v) else 0.0,
            "by_month": {k: float(x) for k, x in df[usd].groupby(month).sum().items()},
            "halves": [{"net": float(h.sum()), "dd": drop(h)} for h in (v[first], v[~first])]}


def sure(now: dict, new: dict, times: int = 2000) -> float:
    """How often `new` still earns more per dollar it falls when the months
    are drawn again at random (the same months for both): 0.5 is a coin."""
    months = sorted(set(now["by_month"]) | set(new["by_month"]))
    m = np.array([[x["by_month"].get(k, 0.0) for k in months] for x in (now, new)])
    pick = np.random.default_rng(0).integers(0, len(months), (times, len(months)))
    eq = np.concatenate([np.zeros((2, times, 1)), m[:, pick].cumsum(axis=2)], axis=2)
    dd = (np.maximum.accumulate(eq, axis=2) - eq).max(axis=2)
    ratio = eq[:, :, -1] / np.maximum(dd, 1.0)
    return float((ratio[1] > ratio[0]).mean())


def verdict(now: dict, new: dict) -> str:
    """mejora: in both halves it earns more for each dollar it falls, and it
    keeps nearly all the money. peor: loses that in both halves, or earns a
    lot less. suerte: better in both, but it could well be chance. igual:
    anything in between, so not worth changing."""
    r = lambda h: h["net"] / h["dd"] if h["dd"] else 0.0                 # noqa: E731
    better = [r(b) > r(a) * 1.05 for a, b in zip(now["halves"], new["halves"])]
    worse = [r(b) < r(a) * 0.95 for a, b in zip(now["halves"], new["halves"])]
    if all(better) and new["net"] >= 0.85 * now["net"]:
        return "mejora" if sure(now, new) >= SURE else "suerte"
    return "peor" if all(worse) or new["net"] < 0.6 * now["net"] else "igual"


def attempt(days: list, start: int, n: int, acc: dict) -> str:
    """One evaluation bought on day `start`, looking also at the worst moment
    of every open trade (fondeo.evaluate does not)."""
    usd, first, bal, floor = MNQ * n, days[start][0], 0.0, -acc["limit"]
    for day, trades in days[start:]:
        if day - first >= DAYS_TO_PASS:
            return "vence"
        today = 0.0
        for pts, worst in trades:
            if bal + today - worst * usd <= floor:
                return "falla"
            today += pts * usd
            if bal + today >= acc["target"]:
                return "pasa"
            if today <= -acc["daily"]:
                break
        bal += today
        floor = max(floor, bal - acc["limit"])
    return "sin terminar"


def funded(df: pd.DataFrame, account: str = APEX) -> dict:
    """The size (1 to 10 MNQ) that passes the most evaluations."""
    acc = ACCOUNTS[account]
    days = [(pd.Timestamp(d).toordinal(), list(zip(g["pts"], g["worst"]))) for d, g in df.groupby("day", sort=True)]
    best = None
    for n in range(1, 11):
        got = [attempt(days, i, n, acc) for i in range(len(days))]
        done = len(got) - got.count("sin terminar")
        r = {"mnq": n, "pass": got.count("pasa") / done if done else 0.0,
             "fail": got.count("falla") / done if done else 0.0, "tries": done}
        if best is None or r["pass"] > best["pass"]:
            best = r
    return best


# --------------------------------------------------------------------------- #
# 1. TENDENCIA with one change at a time
# --------------------------------------------------------------------------- #
def frame(trades: list) -> pd.DataFrame:
    df = pd.DataFrame([{"day": str(t.opened.date()), "a": t.opened, "z": t.closed, "side": t.side,
                        "pts": t.points - COST, "worst": max(t.worst, 0.0) + COST} for t in trades],
                      columns=["day", "a", "z", "side", "pts", "worst"])
    df["usd"] = df["pts"] * MNQ * SIZE
    return df


def saved(mk, name: str, x: Extra, trades: list) -> tuple[dict, pd.DataFrame]:
    """One change saved like a set up's backtest, so its PDF is the same."""
    from strategy_lab import as_run
    at = lambda t: int(np.searchsorted(mk.t, np.datetime64(t)))              # noqa: E731
    why = {"vuelve": "VUELVE", "cierre": "EOD", "stop": "STOP"}
    risk = lambda t: t.entry * x.stop / 100 if x.stop else max(0.25, abs(t.entry - t.line))  # noqa: E731
    run, rows = as_run(mk, name, name, [(at(t.opened), at(t.closed), t.side > 0, t.entry, t.exit, risk(t), None, why[t.why])
                                        for t in trades], MNQ * SIZE, f"{SIZE} MNQ")
    run["meta"]["strategy"] = f"TENDENCIA · {name}"
    return run, rows


def changes(m1: pd.DataFrame, say=print, runs: list | None = None) -> tuple[list[dict], dict]:
    """`runs` receives (run, one row per trade) of each change."""
    ready = trend.sessions(m1)
    if runs is not None:
        from strategy_lab import Market
        mk = Market(m1)
    rows, frames = [], {}
    for name, about, x in CHANGES:
        trades = trend.simulate(m1, extra=x, ready=ready)
        df = frame(trades)
        if df.empty:
            raise SystemExit("No hay suficientes días de datos para TENDENCIA.")
        r = {"name": name, "about": about, **measure(df), "apex": funded(df)}
        frames[name] = df
        r["verdict"] = "base" if not rows else verdict(rows[0], r)
        rows.append(r)
        if runs is not None:
            runs.append(saved(mk, name, x, trades))
        say(f"  {name:<18} {r['n']:>5} trades  neto {r['net']:>+10,.0f}  peor caída {-r['dd']:>+9,.0f}  "
            f"años {r['won']}/{len(r['years'])}  Apex {APEX}: pasan {r['apex']['pass']:.0%} con {r['apex']['mnq']} MNQ  "
            f"{r['verdict']}", flush=True)
    return rows, frames


# --------------------------------------------------------------------------- #
# 2. TENDENCIA next to the FVG 15
# --------------------------------------------------------------------------- #
def fvg_run(folder: Path, setup: int = 10) -> tuple[str, dict, pd.DataFrame] | None:
    """The saved backtest of "Set up 10" that covers the most of the period:
    (id, meta, one row per trade). None if there is none with its trades."""
    found = []
    for f in sorted(folder.glob("*.json")) if folder.exists() else []:
        csv = f.with_suffix("").with_suffix(".shadow.csv")
        try:
            meta = json.loads(f.read_text()).get("meta") or {}
        except (OSError, ValueError, AttributeError):
            continue
        if str(meta.get("strategy", "")).split(" · ")[0] == f"Set up {setup}" and meta.get("engine", 1) >= 2 \
                and meta.get("symbol") == "NQ" and csv.exists() and meta.get("start") and meta.get("end"):
            days = (pd.Timestamp(meta["end"]) - max(pd.Timestamp(meta["start"]), pd.Timestamp(START))).days
            found.append((days, f.stem, meta, csv))
    for _, rid, meta, csv in sorted(found, key=lambda x: (x[0], x[1]), reverse=True):
        df = pd.read_csv(csv, low_memory=False)
        if not {"approved", "date", "minute", "direction", "pnl_pts"} <= set(df):
            continue
        df = df[df["approved"].astype(str) == "True"].dropna(subset=["date", "minute", "pnl_pts"])
        at = pd.to_datetime(df["date"]) + pd.to_timedelta(df["minute"], unit="m")
        out = pd.DataFrame({"day": df["date"].astype(str), "a": at, "side": np.where(df["direction"] == "LONG", 1, -1),
                            "pts": df["pnl_pts"].astype(float) - COST}).sort_values("a")
        return rid, meta, out.reset_index(drop=True)
    return None


def with_trend(fvg: pd.DataFrame, tr: pd.DataFrame) -> np.ndarray:
    """What TENDENCIA was holding when each FVG 15 trade came in: 1 the same
    side, -1 the other one, 0 nothing. Only what was known at that minute."""
    a, z, side = tr["a"].to_numpy(), tr["z"].to_numpy(), tr["side"].to_numpy()
    at = fvg["a"].to_numpy()
    i = np.searchsorted(a, at, side="right") - 1
    held = np.where((i >= 0) & (at < z[np.clip(i, 0, None)]), side[np.clip(i, 0, None)], 0)
    return held * fvg["side"].to_numpy()


def mix(tr: pd.DataFrame, fvg: pd.DataFrame, stop: pd.DataFrame | None = None) -> dict:
    lo, hi = max(tr["day"].min(), fvg["day"].min()), min(tr["day"].max(), fvg["day"].max())
    tr, fvg = (d[(d["day"] >= lo) & (d["day"] <= hi)].reset_index(drop=True) for d in (tr, fvg))
    if len(tr) < 30 or len(fvg) < 30:
        return {"error": "Las dos pruebas casi no comparten fechas."}
    held = with_trend(fvg, tr)

    def both(a: int, b: int, f=fvg, t=tr) -> dict:
        x = pd.concat([d.assign(usd=d["pts"] * MNQ * n) for d, n in ((t, a), (f, b)) if n])
        # one line per day: the two run at once, so only the day's sum is comparable
        return measure(x.groupby("day", sort=True)["usd"].sum().reset_index())
    rows = [("Solo TENDENCIA", "5 MNQ", both(5, 0)), ("Solo FVG 15", "5 MNQ", both(0, 5)),
            ("Mezcla 3 y 2", "3 MNQ en TENDENCIA y 2 en FVG 15", both(3, 2)),
            ("Mezcla 2 y 3", "2 MNQ en TENDENCIA y 3 en FVG 15", both(2, 3)),
            ("Mezcla 3 y 2, de acuerdo", "Igual, pero el FVG 15 no entra contra TENDENCIA", both(3, 2, fvg[held >= 0])),
            ("Los dos completos", "5 y 5: el doble de contratos y de riesgo", both(5, 5))]
    if stop is not None:                         # Set ups 10 and 30: the pair in one Discord channel
        rows.append(("Los dos, con stop 0.25 %", "5 y 5: los Set ups 10 y 30",
                     both(5, 5, t=stop[(stop["day"] >= lo) & (stop["day"] <= hi)])))
    d = pd.DataFrame({"t": tr.groupby("day")["pts"].sum(), "f": fvg.groupby("day")["pts"].sum()})
    two = d.dropna()
    filled = d.fillna(0.0)
    group = lambda k: {"n": int((held == k).sum()), "usd": float(fvg["pts"][held == k].sum() * MNQ * SIZE)}  # noqa: E731
    out = [{"name": n, "about": a, **m} for n, a, m in rows]
    for r in out:
        r["verdict"] = "base" if r is out[0] else verdict(out[0], r)
    return {"start": lo, "end": hi, "rows": out, "corr": float(filled["t"].corr(filled["f"])),
            "both_lost": float(((two["t"] < 0) & (two["f"] < 0)).mean()) if len(two) else 0.0,
            "agree": {"mismo": group(1), "contra": group(-1), "nada": group(0)}}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data", default="DATABENTO")
    ap.add_argument("--start", default=START)
    ap.add_argument("--end", default=pd.Timestamp.now().strftime("%Y-%m-%d"))
    ap.add_argument("--runs-dir", default=str(ROOT / "data_store" / "backtests"))
    ap.add_argument("--json-out")
    a = ap.parse_args()
    from strategy_lab import load_1m
    m1 = load_1m("NQ", a.data, a.start, a.end)
    print(f"== TENDENCIA · NQ {m1.index[0].date()} → {m1.index[-1].date()} · {SIZE} MNQ, costos incluidos ==")
    runs: list = []
    rows, frames = changes(m1, runs=runs if a.json_out else None)
    print("\n== Mezclada con el FVG 15 VWAP (Set up 10) ==")
    got = fvg_run(Path(a.runs_dir))
    if got is None:
        m = {"error": 'Falta el backtest del Set up 10. Córrelo desde 2018 en "Nueva prueba" y repite esto.'}
    else:
        rid, meta, fvg = got
        m = {**mix(frames[CHANGES[0][0]], fvg, frames.get("Stop 0.25 %")), "run": rid, "label": meta["strategy"]}
    if m.get("error"):
        print("  " + m["error"])
    for r in m.get("rows", []):
        print(f"  {r['name']:<26} neto {r['net']:>+10,.0f}  peor caída {-r['dd']:>+9,.0f}  "
              f"años {r['won']}/{len(r['years'])}  meses en verde {r['months']:.0%}  {r['verdict']}")
    for r in [*rows, *m.get("rows", [])]:
        r.pop("by_month", None)
    if a.json_out:
        res = {
            "start": str(m1.index[0].date()), "end": str(m1.index[-1].date()), "split": SPLIT, "account": APEX,
            "luck": by_luck(ACCOUNTS[APEX]), "changes": rows, "mix": m}
        out = Path(a.json_out)
        folder = out.parent / "runs"
        folder.mkdir(parents=True, exist_ok=True)
        ids = [f"{out.stem}-{i}" for i in range(len(runs))]
        for i, (rid, (run, trades)) in enumerate(zip(ids, runs)):
            trades.to_csv(folder / f"{rid}.shadow.csv", index=False)
            # the first one carries this page's own summary, for the PDF's cover
            (folder / f"{rid}.json").write_text(json.dumps({**run, "mejorar": res} if i == 0 else run))
        out.write_text(json.dumps({**res, "pdf": ids}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
