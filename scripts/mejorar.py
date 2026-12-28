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
from dataclasses import replace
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
# by hand: late orders, and the accounts it could be traded in
# --------------------------------------------------------------------------- #
HAND = Extra(stop=0.25)                 # Set up 30
LATE = (0, 1, 5, 10, 15)                # minutes
# floor: "dia" = the loss limit follows the best closing balance; "momento" = also the
# best moment of an open trade. stops: where it stops rising. daily "fin" = the account is
# lost, "pausa" = no more trades that day. pay: profit needed for a first payout.
# eval: target, trailing limit (closing balance), daily loss, days to pass (None = no
# deadline) and how much of the profit the best day may be.
FUNDED = [
    {"name": "Apex 25K EOD", "about": "Evaluación: +$1,500 en 30 días. Luego 5 días de $100 y dejar un colchón de $1,100.",
     "eval": {"target": 1500.0, "limit": 1000.0, "daily": 500.0, "deadline": 30, "best": 1.0},
     "floor": "dia", "limit": 1000.0, "stops": 100.0, "daily": 500.0, "end": "pausa",
     "pay": 1600.0, "days": 5, "day_min": 100.0, "best": 0.50},
    {"name": "Apex 50K EOD", "about": "Primero la evaluación: +$3,000 en 30 días. Luego 5 días de $250 y dejar un colchón de $2,100.",
     "eval": {"target": 3000.0, "limit": 2000.0, "daily": 1000.0, "deadline": 30, "best": 1.0}, "floor": "dia", "limit": 2000.0, "stops": 100.0, "daily": 1000.0, "end": "pausa",
     "pay": 2600.0, "days": 5, "day_min": 250.0, "best": 0.50},
    {"name": "50K sin fecha límite", "about": "Como la de Topstep: +$3,000 sin fecha límite y ningún día más del 55 %. "
     "Luego 5 días de $150 y $1,000 ganados, para retirar la mitad (esta última parte falta confirmarla).",
     "eval": {"target": 3000.0, "limit": 2000.0, "daily": 1000.0, "deadline": None, "best": 0.55, "stops": 0.0},
     "floor": "dia", "limit": 2000.0, "stops": 0.0, "daily": 1000.0, "end": "pausa",
     "pay": 1000.0, "days": 5, "day_min": 150.0, "best": 1.0},
    {"name": "Instantánea, límite en vivo", "about": "La de la captura: caída de $1,500 que sube con tu mejor momento; perder $1,000 en un día la cierra. Su primer retiro puede ser de solo $500: por eso llega más fácil.",
     "eval": None, "floor": "momento", "limit": 1500.0, "stops": None, "daily": 1000.0, "end": "fin",
     "pay": 500.0, "days": 2, "day_min": 0.01, "best": 0.55},
]


def payout(days: list, start: int, n: int, a: dict) -> tuple[str, int]:
    """One funded account from day `start` until its first payout ("cobra") or
    until it is lost ("pierde"), and which day that was. `days`: [(day, [(pts, worst, best)])]."""
    usd, bal, top, floor = MNQ * n, 0.0, 0.0, -a["limit"]
    good, biggest = 0, 0.0
    cap = float("inf") if a["stops"] is None else a["stops"]
    for k in range(start, len(days)):
        trades = days[k][1]
        today = 0.0
        for pts, worst, best in trades:
            if bal + today - worst * usd <= floor:
                return "pierde", k
            if a["end"] == "fin" and today - worst * usd <= -a["daily"]:
                return "pierde", k
            if a["floor"] == "momento":
                top = max(top, bal + today + best * usd)
                floor = min(max(floor, top - a["limit"]), cap)
            today += pts * usd
            if bal + today <= floor:                         # it gave back too much of its best moment
                return "pierde", k
            if today <= -a["daily"]:
                break
        bal += today
        if a["floor"] == "dia":
            top = max(top, bal)
            floor = min(max(floor, top - a["limit"]), cap)
        good += today >= a["day_min"]
        biggest = max(biggest, today)
        if bal >= a["pay"] and good >= a["days"] and biggest <= a["best"] * bal:
            return "cobra", k
    return "sin terminar", len(days)


def _passes(days: list, start: int, n: int, acc: dict) -> int | None:
    """The first day of the funded account if the evaluation passes; -1 if it
    is lost or runs out of time; None if the data ends first."""
    usd, first, bal, floor, biggest = MNQ * n, days[start][0], 0.0, -acc["limit"], 0.0
    for k in range(start, len(days)):
        if acc["deadline"] and days[k][0] - first >= acc["deadline"]:
            return -1
        today = 0.0
        for pts, worst, _ in days[k][1]:
            if bal + today - worst * usd <= floor:
                return -1
            today += pts * usd
            if bal + today >= acc["target"] and max(biggest, today) <= acc["best"] * (bal + today):
                return k + 1
            if today <= -acc["daily"]:
                break
        bal += today
        biggest = max(biggest, today)
        floor = max(floor, min(bal - acc["limit"], acc.get("stops", float("inf"))))
    return None


def accounts(df: pd.DataFrame, sizes=(1, 2, 3, 5, 8)) -> list[dict]:
    """For each account and size: of every 100 bought, how many reach a first
    payout, and the usual calendar days from buying it to asking for it. One is
    bought every third trading day."""
    days = [(pd.Timestamp(d).toordinal(), list(zip(g["pts"], g["worst"], g["best"]))) for d, g in df.groupby("day", sort=True)]
    out = []
    for a in FUNDED:
        rows = []
        for n in sizes:
            tries = paid = passed = 0
            took = []
            for s in range(0, len(days), 3):
                k = s if a["eval"] is None else _passes(days, s, n, a["eval"])
                if k is None:
                    continue
                got, z = ("pierde", k) if k < 0 else payout(days, k, n, a) if k < len(days) else ("sin terminar", k)
                if got == "cobra":
                    took.append(days[z][0] - days[s][0] + 1)
                if got == "sin terminar":
                    continue
                tries, paid, passed = tries + 1, paid + (got == "cobra"), passed + (k >= 0)
            rows.append({"mnq": n, "tries": tries, "paid": paid / tries if tries else 0.0,
                         "wait": float(np.median(took)) if took else None,
                         "passed": passed / tries if tries and a["eval"] else None})
        out.append({"name": a["name"], "about": a["about"], "sizes": rows})
    return out


def by_hand(m1: pd.DataFrame, ready: list, fvg: pd.DataFrame | None = None) -> dict:
    rows, hand = [], None
    for late in LATE:
        df = frame(trend.simulate(m1, extra=replace(HAND, late=late), ready=ready))
        m = measure(df)
        m.pop("by_month")
        rows.append({"late": late, **m})
        hand = df if late == 1 else hand
    who = [("TENDENCIA con stop", "Set up 30", hand)]
    if fvg is not None:
        lo, hi = max(hand["day"].min(), fvg["day"].min()), min(hand["day"].max(), fvg["day"].max())
        cut = lambda d: d[(d["day"] >= lo) & (d["day"] <= hi)]                # noqa: E731
        who = [(n, a, cut(d)) for n, a, d in who] + [
            ("FVG 15 VWAP", "Set up 10", cut(fvg)),
            ("Los dos en la misma cuenta", "esos MNQ en cada uno", pd.concat([cut(hand), cut(fvg)]).sort_values("a"))]
    return {"late": rows, "accounts": [{**c, "who": n, "note": a} for n, a, d in who for c in accounts(d)]}


# --------------------------------------------------------------------------- #
# 1. TENDENCIA with one change at a time
# --------------------------------------------------------------------------- #
def frame(trades: list) -> pd.DataFrame:
    df = pd.DataFrame([{"day": str(t.opened.date()), "a": t.opened, "z": t.closed, "side": t.side,
                        "pts": t.points - COST, "worst": max(t.worst, 0.0) + COST, "best": max(t.best, 0.0)} for t in trades],
                      columns=["day", "a", "z", "side", "pts", "worst", "best"])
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


def changes(m1: pd.DataFrame, say=print, runs: list | None = None, ready: list | None = None) -> tuple[list[dict], dict]:
    """`runs` receives (run, one row per trade) of each change."""
    ready = trend.sessions(m1) if ready is None else ready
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
                            "pts": df["pnl_pts"].astype(float) - COST})
        # the best and worst moment of each trade, when the backtest kept them
        risk = lambda c: (df[c] * df["risk_pts"]).astype(float) if {c, "risk_pts"} <= set(df) else 0.0 * out["pts"]  # noqa: E731
        out["best"] = np.maximum(np.maximum(risk("mfe_r").fillna(0.0), out["pts"]), 0.0)
        out["worst"] = np.maximum(np.maximum(-risk("mae_r").fillna(0.0) + COST, -out["pts"]), 0.0)
        out = out.sort_values("a")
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
    ready = trend.sessions(m1)
    rows, frames = changes(m1, runs=runs if a.json_out else None, ready=ready)
    got = fvg_run(Path(a.runs_dir))
    hand = by_hand(m1, ready, got[2] if got else None)
    print("\n== A mano (Set up 30, stop 0.25 %) ==")
    for r in hand["late"]:
        print(f"  {r['late']:>2} min tarde   neto {r['net']:>+10,.0f}  peor caída {-r['dd']:>+9,.0f}  años {r['won']}/{len(r['years'])}")
    for c in hand["accounts"]:
        print(f"  {c['who']} en {c['name']}: llegan a un primer retiro " + " · ".join(
            f"{x['mnq']} MNQ {x['paid']:.0%}" + (f" en {x['wait']:.0f} días" if x["wait"] else "") for x in c["sizes"]))
    print("\n== Mezclada con el FVG 15 VWAP (Set up 10) ==")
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
            "luck": by_luck(ACCOUNTS[APEX]), "changes": rows, "mix": m, "hand": hand}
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
