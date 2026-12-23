"""Funded-account calculator: how many Apex evaluations a set up would PASS.

    PYTHONPATH=. .venv/bin/python scripts/fondeo.py data_store/backtests/<id>.json
    PYTHONPATH=. .venv/bin/python scripts/fondeo.py <id>.json --cuenta 50K --descuento 90

It reads a dashboard backtest (its trade-by-trade equity, costs included) and
buys an evaluation on EVERY trading day of the period: from that day on, the
set up's real trades, in order, until the account reaches its target (PASA),
falls to its loss limit (FALLA) or 30 days go by (VENCE: it is paid again).

Rules: Apex 4.0, the end-of-day (EOD) drawdown plan, as several reviews
describe it in 2026 (Apex's own pages could not be read from here, and the
reviews disagree on prices): the limit follows the best DAILY closing balance;
past the daily loss limit there are no more trades that day.
Simplifications: an open trade's worst moment is not checked, nor consistency
rules, so the real pass rate is somewhat LOWER. Paper only.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

# target, trailing limit, daily loss limit, LIST price (paid once), activation
# when it passes, most MNQ tried
ACCOUNTS = {
    "25K": {"target": 1500.0, "limit": 1000.0, "daily": 500.0, "price": 390.0, "activation": 109.0, "max": 10},
    "50K": {"target": 3000.0, "limit": 2000.0, "daily": 1000.0, "price": 490.0, "activation": 109.0, "max": 20},
    "100K": {"target": 6000.0, "limit": 3000.0, "daily": 1500.0, "price": 790.0, "activation": 109.0, "max": 30},
    "150K": {"target": 9000.0, "limit": 4000.0, "daily": 2000.0, "price": 1490.0, "activation": 109.0, "max": 40},
}
DAYS_TO_PASS = 30                    # calendar days an evaluation lasts
DISCOUNT = 90.0                      # % off the list price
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


def by_day(trades: pd.DataFrame) -> list[tuple[int, list[float]]]:
    """[(day number, that day's trades in points)], in order."""
    return [(d.toordinal(), g["pts"].tolist()) for d, g in trades.groupby("day", sort=True)]


def evaluate(days: list, start: int, contracts: int, acc: dict) -> tuple[str, int]:
    """("pasa" | "falla" | "vence" | "sin terminar", calendar days it took)."""
    usd, first = USD_PER_POINT_MNQ * contracts, days[start][0]
    bal, floor = 0.0, -acc["limit"]
    for day, pts in days[start:]:
        if day - first >= DAYS_TO_PASS:
            return "vence", DAYS_TO_PASS
        today = 0.0
        for p in pts:
            today += p * usd
            if bal + today <= floor:
                return "falla", day - first + 1
            if bal + today >= acc["target"]:
                return "pasa", day - first + 1
            if today <= -acc["daily"]:
                break                              # done for the day
        bal += today
        floor = max(floor, bal - acc["limit"])
    return "sin terminar", days[-1][0] - first + 1


def simulate(days: list, contracts: int, acc: dict) -> dict:
    out: dict[str, list[int]] = {"pasa": [], "falla": [], "vence": [], "sin terminar": []}
    for s in range(len(days)):
        res, n = evaluate(days, s, contracts, acc)
        out[res].append(n)
    done = len(out["pasa"]) + len(out["falla"]) + len(out["vence"])
    share = lambda k: len(out[k]) / done if done else 0.0
    return {"contracts": contracts, "tries": done, "pass_rate": share("pasa"),
            "fail_rate": share("falla"), "expire_rate": share("vence"),
            "days_pass": float(np.median(out["pasa"])) if out["pasa"] else None}


def monthly_per_mnq(run: dict, trades: pd.DataFrame) -> float:
    """Average dollars per month of ONE MNQ over the whole period."""
    m = run.get("meta") or {}
    months = max((pd.Timestamp(m["end"]) - pd.Timestamp(m["start"])).days / 30.44, 1.0)
    return float(trades["pts"].sum()) * USD_PER_POINT_MNQ / months


def sane_max(days: list, acc: dict) -> int:
    """The most MNQ the account can bear: an average losing trade takes a
    quarter of the loss limit at most. Bigger, one trade decides the account
    and even a losing strategy "passes" as often as a coin toss."""
    lost = [-p for _d, pts in days for p in pts if p < 0]
    avg = (sum(lost) / len(lost) if lost else 1.0) * USD_PER_POINT_MNQ
    return max(1, min(acc["max"], int(0.25 * acc["limit"] / avg)))


def by_luck(acc: dict) -> float:
    """How many pass with NO edge at all (a fair coin with big bets)."""
    return acc["limit"] / (acc["limit"] + acc["target"])


def best_size(days: list, acc: dict) -> dict:
    """The number of MNQ, within sane_max, that passes the most evaluations."""
    return max((simulate(days, n, acc) for n in range(1, sane_max(days, acc) + 1)),
               key=lambda r: (r["pass_rate"], -r["contracts"]))


def table(run: dict, cuenta: str) -> dict:
    """One set up in one account size, for the dashboard."""
    trades = trades_of(run)
    return {"monthly_per_mnq": monthly_per_mnq(run, trades),
            "best": best_size(by_day(trades), ACCOUNTS[cuenta])}


def report(run: dict, cuenta: str, discount: float = DISCOUNT) -> str:
    acc, meta = ACCOUNTS[cuenta], run.get("meta") or {}
    trades = trades_of(run)
    days, pay = by_day(trades), acc["price"] * (1 - discount / 100)
    best = best_size(days, acc)["contracts"]
    sizes = sorted({max(1, best - 1), best, best + 1})
    lines = [f"== Apex {cuenta} (EOD) · {meta.get('strategy', '?')} · "
             f"{meta.get('start')} → {meta.get('end')} ==",
             f"Meta +${acc['target']:,.0f} en {DAYS_TO_PASS} días · límite ${acc['limit']:,.0f} · "
             f"máximo del día −${acc['daily']:,.0f}",
             f"Evaluación ${acc['price']:,.0f} con {discount:g} % de descuento = ${pay:,.0f} · "
             f"activación ${acc['activation']:,.0f} al aprobar",
             f"Referencia: apostando grande al azar pasan ~{by_luck(acc):.0%}. Aquí el tamaño se limita "
             "a uno que la cuenta aguante.", "",
             f"  {'MNQ':>4} {'pasan':>6} {'pierden':>8} {'vencen':>7} {'días':>5} {'gasto por aprobada':>19}"]
    for n in sizes:
        r = simulate(days, n, acc)
        cost = f"≈ ${pay / r['pass_rate'] + acc['activation']:,.0f}" if r["pass_rate"] else "nunca pasa"
        lines.append(f"  {n:>4} {r['pass_rate']:>6.0%} {r['fail_rate']:>8.0%} {r['expire_rate']:>7.0%} "
                     f"{(r['days_pass'] or 0):>5.0f} {cost:>19}" + ("  ← mejor" if n == best else ""))
    return "\n".join(lines)


NOTE = ("Compra una evaluación cada día del backtest. En la realidad pasan MENOS: no se mira el\n"
        "peor momento de un trade abierto ni las reglas de consistencia. Precios y reglas de\n"
        "reseñas de 2026, que no coinciden entre sí: confírmalos en la página de Apex. Apex no\n"
        "permite bots automáticos en cuentas aprobadas.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("json", help="data_store/backtests/<id>.json")
    ap.add_argument("--cuenta", default="todas", choices=["todas", *ACCOUNTS])
    ap.add_argument("--descuento", type=float, default=DISCOUNT, help="%% de descuento en la evaluación")
    a = ap.parse_args()
    run = json.loads(Path(a.json).read_text())
    for name in (ACCOUNTS if a.cuenta == "todas" else [a.cuenta]):
        print(report(run, name, a.descuento) + "\n")
    print(NOTE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
