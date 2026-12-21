"""Funded-account calculator: how many evaluations a set up would PASS.

    PYTHONPATH=. .venv/bin/python scripts/fondeo.py data_store/backtests/<id>.json
    PYTHONPATH=. .venv/bin/python scripts/fondeo.py <id>.json --cuenta 50K --contratos 1,2,3

It reads a dashboard backtest (its trade-by-trade equity, costs included) and
starts an evaluation on EVERY trading day of the period: from that day on, the
set up's real trades, in order, until the account either reaches its profit
target (PASA) or falls to its loss limit (FALLA). The limit trails the best
closed balance and stops trailing at the starting balance (the usual rule).

Simplifications, on purpose: the limit is checked on closed trades (not on the
open trade's worst moment), there is no daily loss limit or consistency rule.
So the real pass rate is somewhat LOWER than this. Paper only.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

# typical evaluation rules (target, trailing loss limit, monthly price) — check
# your firm's current ones and pass --meta / --limite to use them
ACCOUNTS = {
    "25K": (1500.0, 1500.0, 100.0),
    "50K": (3000.0, 2000.0, 150.0),
    "100K": (6000.0, 3000.0, 250.0),
    "150K": (9000.0, 4500.0, 350.0),
}
USD_PER_POINT_MNQ = 2.0


def trades_of(run: dict) -> pd.DataFrame:
    """One row per closed trade: its day (ET) and its points after costs."""
    eq = run.get("equity") or []
    if not eq:
        raise SystemExit("Ese backtest no tiene trades.")
    df = pd.DataFrame(eq)
    df["t"] = pd.to_datetime(df["t"], utc=True).dt.tz_convert("America/New_York")
    df["pts"] = df["cum_pts"].diff().fillna(df["cum_pts"])
    df["day"] = df["t"].dt.date
    return df[["day", "pts"]].reset_index(drop=True)


def evaluate(pts: np.ndarray, start: int, usd_per_trade_pt: float, target: float,
             limit: float) -> tuple[str, int]:
    """("pasa" | "falla" | "sin terminar", trades used) from trade `start` on."""
    bal = peak = 0.0
    for k in range(start, len(pts)):
        bal += pts[k] * usd_per_trade_pt
        peak = max(peak, bal)
        floor = min(peak - limit, 0.0)          # trails up to the starting balance
        if bal >= target:
            return "pasa", k - start + 1
        if bal <= floor:
            return "falla", k - start + 1
    return "sin terminar", len(pts) - start


def simulate(trades: pd.DataFrame, contracts: int, target: float, limit: float) -> dict:
    pts = trades["pts"].to_numpy()
    usd = USD_PER_POINT_MNQ * contracts
    # one evaluation per trading day: it starts with that day's first trade
    starts = trades.drop_duplicates("day").index.to_numpy()
    days = trades["day"].to_numpy()
    out = {"pasa": [], "falla": [], "sin terminar": []}
    for s in starts:
        res, n = evaluate(pts, s, usd, target, limit)
        out[res].append(len(set(days[s:s + n])))      # trading days it took
    done = len(out["pasa"]) + len(out["falla"])
    rate = len(out["pasa"]) / done if done else 0.0
    return {"contracts": contracts, "tries": done, "pass_rate": rate,
            "days_pass": float(np.median(out["pasa"])) if out["pasa"] else None,
            "days_fail": float(np.median(out["falla"])) if out["falla"] else None}


def report(run: dict, cuenta: str, contracts: list[int], target: float, limit: float,
           price: float) -> str:
    trades = trades_of(run)
    meta = run.get("meta") or {}
    lines = [f"== Calculadora de fondeo · {meta.get('strategy', '?')} · "
             f"{meta.get('start')} → {meta.get('end')} ({len(trades)} trades) ==",
             f"Cuenta {cuenta}: meta +${target:,.0f} · límite de pérdida ${limit:,.0f} "
             f"(sigue al mejor saldo) · evaluación ≈ ${price:,.0f}",
             f"Una evaluación empezando cada día del período; MNQ a $2 por punto, costos incluidos.",
             "",
             f"  {'MNQ':>4} {'pasa':>7} {'intentos':>9} {'días si pasa':>13} {'días si falla':>14}"
             f" {'costo por cuenta aprobada':>27}"]
    for n in contracts:
        r = simulate(trades, n, target, limit)
        tries = (1 / r["pass_rate"]) if r["pass_rate"] else float("inf")
        cost = f"≈ ${price * tries:,.0f}" if np.isfinite(tries) else "nunca pasa"
        lines.append(f"  {n:>4} {r['pass_rate']:>7.0%} {r['tries']:>9} "
                     f"{(r['days_pass'] or 0):>13.0f} {(r['days_fail'] or 0):>14.0f} {cost:>27}")
    lines += ["",
              "Cómo leerlo: 'pasa' = de cada 100 evaluaciones, cuántas llegan a la meta antes del",
              "límite. 'costo por cuenta aprobada' = lo que pagarías en evaluaciones, en promedio,",
              "hasta aprobar una. El límite se mira al cerrar cada trade y no hay límite diario:",
              "en la realidad el % es algo MÁS BAJO. Revisa las reglas actuales de tu empresa."]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("json", help="data_store/backtests/<id>.json")
    ap.add_argument("--cuenta", default="todas", choices=["todas", *ACCOUNTS])
    ap.add_argument("--contratos", default="1,2,3", help="MNQ a probar, p.ej. 1,2,3")
    ap.add_argument("--meta", type=float, help="meta de ganancia en $ (cambia la de la cuenta)")
    ap.add_argument("--limite", type=float, help="límite de pérdida en $ (cambia el de la cuenta)")
    a = ap.parse_args()
    run = json.loads(Path(a.json).read_text())
    contracts = [int(x) for x in a.contratos.split(",") if x.strip()]
    for name in (ACCOUNTS if a.cuenta == "todas" else [a.cuenta]):
        target, limit, price = ACCOUNTS[name]
        print(report(run, name, contracts, a.meta or target, a.limite or limit, price))
        print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
