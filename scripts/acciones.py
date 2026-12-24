"""FVG 15 on stocks, day trading, long and short, with leverage. Paper only.

    PYTHONPATH=. .venv/bin/python scripts/acciones.py                        # $1,000, 2x, long + short
    PYTHONPATH=. .venv/bin/python scripts/acciones.py --capital 500 --apalancamiento 1 --solo-long
    PYTHONPATH=. .venv/bin/python scripts/acciones.py --offline              # reuse the saved candles

The rules of Set up 1 (GHOST) on each stock of the list, on 15-minute candles:
  * a price gap (FVG) made TODAY, the first return to it, and a 15-minute
    candle that reacts there (closes past the gap's middle);
  * the zone, stop and target sizes are the ones of Set up 1, scaled to the
    stock's own average candle (the last 20 of 15 minutes): stop of about 1 to
    1.75 candles, target 3 times the stop;
  * halfway to the target it closes 40 % and the stop goes to the entry;
  * enters from 10:15 to 15:00 at the next 5-minute open, everything closed at
    15:55 (never held overnight, so no overnight interest).

Money: the buying power (capital x leverage) is split in equal parts, one per
open position (2 by default). Fills are 0.03 % worse on each side (1 cent at
least), and when a candle touches both the stop and the target it counts as
the stop. The size does not grow with the profits.

Data: Yahoo's 5-minute candles, which only go back about 60 days. Every run
adds the new ones to market_data/m5, so the test gets longer with time.
Sixty days are enough to see it work, NOT to trust it. It never places an order.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from signal_engine.config.schema import EngineConfig  # noqa: E402
from signal_engine.setups.zone_retrace import CONFIRMED, _Bars, find_zones, judge_zone  # noqa: E402

DATA_DIR = ROOT / "market_data" / "m5"
STOCKS = ("NVDA", "TSLA", "AMD", "META", "AMZN", "AAPL", "MSFT", "GOOGL", "AVGO", "PLTR")
NY = "America/New_York"
FIRST, LAST, FLAT = "10:15", "15:00", "15:55"
PARTIAL, SLIP, CENT = 0.4, 0.0003, 0.01


# --------------------------------------------------------------------------- #
# data: 5-minute candles, indexed by the time they OPEN (New York, no zone)
# --------------------------------------------------------------------------- #
def download(ticker: str) -> pd.DataFrame:
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
           "?interval=5m&range=60d&includePrePost=false")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        res = json.loads(resp.read())["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    idx = pd.to_datetime(res["timestamp"], unit="s", utc=True)
    df = pd.DataFrame({k: q[k] for k in ("open", "high", "low", "close")}, index=idx).dropna()
    df = df[df.index + pd.Timedelta(minutes=5) <= pd.Timestamp.now(tz="UTC")]    # finished candles only
    df.index = df.index.tz_convert(NY).tz_localize(None)
    return clean(df)


def clean(df: pd.DataFrame) -> pd.DataFrame:
    hm = df.index.strftime("%H:%M")
    df = df[(hm >= "09:30") & (hm < "16:00") & (df.index.minute % 5 == 0) & (df.index.second == 0)]
    df.index.name = "open_time"
    return df[~df.index.duplicated(keep="last")].sort_index()


def merge(old: pd.DataFrame, new: pd.DataFrame) -> pd.DataFrame:
    """Old and new candles together; a split since then rescales the old ones."""
    both = old.index.intersection(new.index)
    if len(both):
        k = float((new.loc[both, "close"] / old.loc[both, "close"]).median())
        if abs(k - 1) > 0.02:
            old = old * k
    return clean(pd.concat([old, new]))


def load(tickers, offline: bool = False, folder: Path = DATA_DIR) -> dict[str, pd.DataFrame]:
    out, failed = {}, []
    for t in dict.fromkeys(tickers):
        f = folder / f"{t}.csv"
        old = pd.read_csv(f, index_col="open_time", parse_dates=True) if f.exists() else None
        if not offline or old is None:
            print(f"  bajando {t}...", file=sys.stderr, flush=True)
            try:
                new = download(t)
                old = merge(old, new) if old is not None else new
                f.parent.mkdir(parents=True, exist_ok=True)
                old.to_csv(f)
            except Exception as exc:  # noqa: BLE001 - one bad ticker never stops the test
                failed.append(f"{t} ({type(exc).__name__})")
        if old is not None and len(old):
            out[t] = old
    if failed:
        print(f"  no se pudo bajar: {', '.join(failed)}", file=sys.stderr)
    return out


# --------------------------------------------------------------------------- #
# signals and trades of one stock
# --------------------------------------------------------------------------- #
@dataclass
class Trade:
    ticker: str
    side: str                 # LONG / SHORT
    opened: str
    closed: str
    entry: float
    stop: float
    target: float
    exit: float               # average price of the closed parts
    why: str                  # objetivo / stop / entrada / cierre
    ret: float                # profit as a share of the money in the position


def fifteen(m5: pd.DataFrame) -> pd.DataFrame:
    """15-minute candles, indexed by the time they CLOSE."""
    g = m5.groupby(m5.index.floor("15min"))
    out = g.agg(open=("open", "first"), high=("high", "max"), low=("low", "min"), close=("close", "last"))
    out.index = out.index + pd.Timedelta(minutes=15)
    return out


def _worse(px: float, buying: bool) -> float:
    d = max(px * SLIP, CENT)
    return px + d if buying else px - d


def walk(bars: pd.DataFrame, long: bool, entry: float, stop: float, target: float):
    """(average exit price, why, when) of a trade opened at the first bar."""
    s = 1 if long else -1
    half, left, got = entry + (target - entry) / 2, 1.0, 0.0
    why = "stop"
    ts = bars.index[0]
    for ts, o, h, lo, c in zip(bars.index, bars["open"], bars["high"], bars["low"], bars["close"]):
        if ts.strftime("%H:%M") >= FLAT:
            return got + left * _worse(o, not long), "cierre", ts
        bad, good = (lo, h) if long else (h, lo)
        if s * (bad - stop) <= 0:                     # a jump over the stop fills at the jump
            px = min(o, stop) if long else max(o, stop)
            return got + left * _worse(px, not long), why, ts + pd.Timedelta(minutes=5)
        if left == 1.0 and s * (good - half) >= 0:
            got, left, stop, why = PARTIAL * half, 1 - PARTIAL, entry, "entrada"
        if s * (good - target) >= 0:
            return got + left * target, "objetivo", ts + pd.Timedelta(minutes=5)
    return got + left * _worse(float(bars["close"].iloc[-1]), not long), "cierre", ts + pd.Timedelta(minutes=5)


def trades_of(ticker: str, m5: pd.DataFrame, params, shorts: bool = True) -> list[Trade]:
    """Every trade of one stock, one at a time."""
    m15 = fifteen(m5)
    candle = (m15["high"] - m15["low"]).rolling(params.atr_bars, min_periods=params.atr_bars // 2).mean()
    out: list[Trade] = []
    for day, today in m15.groupby((m15.index - pd.Timedelta(minutes=1)).normalize()):
        five = m5[m5.index.normalize() == day]
        free = day
        for i in range(3, len(today)):
            N = today.index[i]
            if not FIRST <= N.strftime("%H:%M") <= LAST or N < free or not candle[N] > 0:
                continue
            p = params.scaled(float(candle[N]) / params.atr_ref_points)
            seen = today.iloc[:i + 1]
            close = float(seen["close"].iloc[-1])
            arrays = _Bars(seen)
            hit = [z for z in find_zones(seen, ticker, p)
                   if (z.bullish or shorts) and (st := judge_zone(z, arrays, p)).state == CONFIRMED and st.at == N]
            rest = five[five.index >= N]
            if not hit or len({z.bullish for z in hit}) > 1 or rest.empty:   # both sides at once: none
                continue
            z = min(hit, key=lambda z: abs(close - z.mid))
            long = z.bullish
            entry = _worse(float(rest["open"].iloc[0]), long)
            dist = min(max(abs(entry - z.origin), p.min_stop_points), p.max_stop_points)
            s = 1 if long else -1
            stop, target = entry - s * dist, entry + s * params.fixed_target_r * dist
            px, why, at = walk(rest, long, entry, stop, target)
            out.append(Trade(ticker, "LONG" if long else "SHORT", N.isoformat(), at.isoformat(), round(entry, 2),
                             round(stop, 2), round(target, 2), round(px, 4), why, s * (px / entry - 1)))
            free = at
    return out


def choose(trades: list[Trade], max_open: int) -> list[Trade]:
    """What one account could take: at most `max_open` at the same time, first
    come first served (the list's order when two arrive together)."""
    order = {t: i for i, t in enumerate(dict.fromkeys(x.ticker for x in trades))}
    taken: list[Trade] = []
    for t in sorted(trades, key=lambda x: (x.opened, order[x.ticker])):
        if sum(1 for o in taken if o.closed > t.opened) < max_open:
            taken.append(t)
    return sorted(taken, key=lambda x: x.closed)


# --------------------------------------------------------------------------- #
# results
# --------------------------------------------------------------------------- #
def _stats(usd) -> dict:
    v = np.array(list(usd), float)
    if not len(v):
        return {"n": 0, "usd": 0.0, "won": None, "pf": None, "avg": None}
    lost = -v[v < 0].sum()
    return {"n": len(v), "usd": float(v.sum()), "won": float((v > 0).mean()),
            "pf": float(v[v > 0].sum() / lost) if lost else None, "avg": float(v.mean())}


def _curve(trades, size) -> tuple[float, float]:
    """(worst fall, worst day) in dollars, both <= 0."""
    if not trades:
        return 0.0, 0.0
    cum = np.cumsum([t.ret * size for t in trades])
    days = pd.Series([t.ret * size for t in trades], index=[t.closed[:10] for t in trades]).groupby(level=0).sum()
    return float((cum - np.maximum.accumulate(np.r_[0.0, cum])[1:]).min()), min(0.0, float(days.min()))


def run(data: dict, capital: float, leverage: float, shorts: bool, max_open: int = 2) -> dict:
    params = EngineConfig.load(strategy="zones").setups.zone_retrace
    every = [t for k, df in data.items() for t in trades_of(k, df, params, shorts)]
    T = choose(every, max_open)
    size = capital * leverage / max_open
    usd = [t.ret * size for t in T]
    days = sorted({d for df in data.values() for d in df.index.strftime("%Y-%m-%d")})
    dd, worst = _curve(T, size)
    mid = days[len(days) // 2] if days else ""
    lev = []
    for x in (1, 2, 4):
        s = capital * x / max_open
        a, b = _curve(T, s)
        lev.append({"x": x, "usd": sum(t.ret * s for t in T), "dd": a, "worst_day": b})
    hold = [float(df["close"].iloc[-1] / df["open"].iloc[0] - 1) for df in data.values() if len(df)]
    part = lambda f: _stats(u for t, u in zip(T, usd) if f(t))      # noqa: E731
    return {"capital": capital, "leverage": leverage, "shorts": shorts, "max_open": max_open, "size": size,
            "start": days[0] if days else None, "end": days[-1] if days else None, "days": len(days),
            "stocks": list(data), "total": {**_stats(usd), "dd": dd, "worst_day": worst},
            "hold": capital * float(np.mean(hold)) if hold else 0.0,
            "halves": [part(lambda t: t.closed[:10] < mid), part(lambda t: t.closed[:10] >= mid)],
            "sides": {k: part(lambda t, k=k: t.side == k) for k in ("LONG", "SHORT")},
            "names": sorted(({"name": k, **part(lambda t, k=k: t.ticker == k)} for k in data),
                            key=lambda r: -r["usd"]),
            "exits": {k: sum(1 for t in T if t.why == k) for k in ("objetivo", "entrada", "cierre", "stop")},
            "leverages": lev,
            "equity": [{"t": t.closed, "cum_pts": float(c)} for t, c in zip(T, np.cumsum(usd))],
            "trades": [{**asdict(t), "usd": u} for t, u in zip(T, usd)][-40:][::-1]}


def money(v: float) -> str:
    return f"{'+' if v >= 0 else '−'}${abs(v):,.2f}"


def report(r: dict) -> str:
    t = r["total"]
    out = [f"== FVG 15 en acciones · {r['start']} → {r['end']} ({r['days']} días de mercado) ==",
           f"Capital ${r['capital']:,.0f} · apalancamiento {r['leverage']:g}x · hasta {r['max_open']} a la vez, "
           f"${r['size']:,.0f} en cada una · {'compras y cortos' if r['shorts'] else 'solo compras'}"]
    if not t["n"]:
        return "\n".join(out + ["Sin trades."])
    pf = lambda s: "—" if s["pf"] is None else f"{s['pf']:.2f}"      # noqa: E731
    out += [f"Resultado {money(t['usd'])} ({t['usd'] / r['capital']:+.1%}) · {t['n']} trades · ganó {t['won']:.0%} · "
            f"factor {pf(t)} · peor caída {money(t['dd'])}",
            f"Comprar la lista y no hacer nada (sin apalancar): {money(r['hold'])}", ""]
    out += [f"  {x['x']}x: {money(x['usd'])} · peor caída {money(x['dd'])} · peor día {money(x['worst_day'])}"
            for x in r["leverages"]]
    out += [""] + [f"  {k:6} {s['n']:>4} trades  {money(s['usd'])}" for k, s in r["sides"].items() if s["n"]]
    out += [""] + [f"  {s['name']:6} {s['n']:>4} trades  {money(s['usd'])}" for s in r["names"]]
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--capital", type=float, default=1000.0)
    ap.add_argument("--apalancamiento", type=float, default=2.0)
    ap.add_argument("--solo-long", action="store_true")
    ap.add_argument("--acciones", default=",".join(STOCKS))
    ap.add_argument("--max-abiertas", type=int, default=2)
    ap.add_argument("--offline", action="store_true")
    ap.add_argument("--json-out")
    a = ap.parse_args()
    started = time.time()
    data = load([t.strip().upper() for t in a.acciones.split(",") if t.strip()], a.offline)
    if not data:
        raise SystemExit("No se pudo bajar ninguna acción de Yahoo. Prueba otra vez en unos minutos.")
    res = run(data, a.capital, a.apalancamiento, not a.solo_long, a.max_abiertas)
    print(report(res))
    if a.json_out:
        Path(a.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.json_out).write_text(json.dumps(res))
    print(f"  ({time.time() - started:.0f} s)", file=sys.stderr)


if __name__ == "__main__":
    main()
