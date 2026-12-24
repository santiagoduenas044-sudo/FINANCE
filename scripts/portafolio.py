"""COSECHA: a monthly-contribution portfolio with swing "opportunities", on
DAILY bars — measured against simply buying QQQ (or VOO) every month.

    PYTHONPATH=. .venv/bin/python scripts/portafolio.py                 # $125/month, 2015 → today
    PYTHONPATH=. .venv/bin/python scripts/portafolio.py --aporte 100 --desde 2020-01-01
    PYTHONPATH=. .venv/bin/python scripts/portafolio.py --offline       # reuse saved CSVs

The budget (--aporte a month) waits until there is an opportunity: you
deposit at that moment (by card: --comision, default 3.85 % of each deposit).
  * BASE (--base, default 0 %: all for opportunities) would go straight into
    QQQ (--base-etf) and never be sold;
  * money nobody used for 3 months goes to QQQ, so it is never idle for long.

Four kinds of opportunity, each measured on its own:
  * SUPER CAÍDA: QQQ or VOO 10 %+ under its 1-year high, then a bounce —
    buy the index, hold up to 60 days (the market's big drops);
  * CAÍDA FUERTE: a stock in a long uptrend falls 7 %+ in one day (usually
    news: earnings, a downgrade...), then bounces — up to 20 days;
  * RETROCESO: the pullback below — up to 20 days;
  * CORTO (--cortos): the mirror of the pullback, betting on a fall.

An opportunity (checked once a day, after the close) in an ETF or ANY stock of
signal_engine/config/portafolio_lista.txt (Ford, SolarEdge... add your own):
  1. uptrend: close above its 200-day average and the 50-day above the 200-day;
  2. pullback: in the last 5 days the low touched the 20-day average;
  3. bounce: today closes above yesterday's high.
It is bought at the NEXT day's open with the waiting cash (at most 3 at a
time, at least $20 each). Stop: below the pullback's low (3–10 % away).
Target: 2× the stop. Time: sold after 20 trading days if neither was hit.
--cortos also bets on a fall (short), the mirror rule: downtrend, a rally up
to the 20-day average, then a close under yesterday's low; stop above the
rally's high, target 2× the stop. When several show up the same day, the strongest of the last 6 months goes
first. Note: the list is today's companies, so the past looks a bit better
than it was (the ones that went bankrupt are not in it).

Prices are Yahoo's daily bars adjusted for splits and dividends (total
return), fractional shares, no commission (Hapi-like) and 0.05 % slippage per
side. Paper only: it never places an order.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "market_data" / "daily"
ETFS = ("QQQ", "VOO", "SMH", "XLK")
STOCKS = ("NVDA", "MSFT", "AAPL", "AMZN", "META", "GOOGL", "AVGO", "TSLA")
LIST_FILE = ROOT / "signal_engine" / "config" / "portafolio_lista.txt"


def watchlist(path: Path = LIST_FILE) -> list[str]:
    """Every ticker in the list file (any company: Ford, SolarEdge...)."""
    out = []
    if path.exists():
        for line in path.read_text().splitlines():
            out += line.split("#")[0].upper().split()
    return out
SLIP = 0.0005


# --------------------------------------------------------------------------- #
# data
# --------------------------------------------------------------------------- #
def download(ticker: str, start: str = "2013-01-01") -> pd.DataFrame:
    """Daily bars from Yahoo, adjusted for splits AND dividends."""
    p1 = int(pd.Timestamp(start, tz="UTC").timestamp())
    p2 = int(time.time())
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
           f"?interval=1d&period1={p1}&period2={p2}&events=div%2Csplit")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        res = json.loads(resp.read())["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    adj = res["indicators"].get("adjclose", [{}])[0].get("adjclose") or q["close"]
    df = pd.DataFrame({"open": q["open"], "high": q["high"], "low": q["low"],
                       "close": q["close"], "adj": adj},
                      index=pd.to_datetime(res["timestamp"], unit="s", utc=True)
                      .tz_convert("America/New_York").normalize().tz_localize(None))
    df = df.dropna()
    f = df["adj"] / df["close"]
    out = pd.DataFrame({"open": df["open"] * f, "high": df["high"] * f,
                        "low": df["low"] * f, "close": df["adj"]})
    out.index.name = "date"
    return out[~out.index.duplicated(keep="last")]


def load(tickers, offline: bool, required=()) -> dict[str, pd.DataFrame]:
    """Saved daily CSVs (downloaded first unless --offline). A ticker that
    cannot be read is skipped with a note, except the `required` ones."""
    out, skipped = {}, []
    for t in dict.fromkeys(tickers):
        f = DATA_DIR / f"{t}.csv"
        try:
            if not offline or not f.exists():       # a new name in the list: fetch it
                print(f"  bajando {t}...", file=sys.stderr, flush=True)
                df = download(t)
                f.parent.mkdir(parents=True, exist_ok=True)
                df.to_csv(f)
            out[t] = pd.read_csv(f, index_col="date", parse_dates=True)
        except Exception as exc:  # noqa: BLE001 - one bad ticker never stops the test
            if t in required:
                raise SystemExit(f"No hay datos de {t} ({type(exc).__name__}); "
                                 "corre sin --offline con internet.")
            skipped.append(t)
    if skipped:
        print(f"  sin datos (se saltan): {', '.join(skipped)}", file=sys.stderr)
    return out


# --------------------------------------------------------------------------- #
# signals
# --------------------------------------------------------------------------- #
def signals(df: pd.DataFrame) -> pd.DataFrame:
    """Per day: whether today's close is an opportunity, and its stop."""
    c, h, lo = df["close"], df["high"], df["low"]
    s20, s50, s200 = c.rolling(20).mean(), c.rolling(50).mean(), c.rolling(200).mean()
    trend = (c > s200) & (s50 > s200)
    touched = (lo <= s20).astype(int).rolling(5).max() == 1
    bounce = c > h.shift(1)
    swing_low = lo.rolling(5).min()
    momentum = c / c.shift(126) - 1                  # the last ~6 months
    # the mirror for a short: downtrend, a rally up to the 20-day, and a break
    down = (c < s200) & (s50 < s200)
    rallied = (h >= s20).astype(int).rolling(5).max() == 1
    breaks = c < lo.shift(1)
    # CAÍDA FUERTE: a 7 %+ one-day fall in the last 5 days of a long uptrend,
    # then a bounce (the low of those days is the stop)
    ret1 = c / c.shift(1) - 1
    fell = (ret1 <= -0.07).astype(int).rolling(5).max() == 1
    long_up = (s200 > s200.shift(20)) & (c > 0.9 * s200)
    # SUPER CAÍDA (used for QQQ / VOO): 10 %+ under the 1-year high, then a bounce
    off_high = c / c.rolling(252, min_periods=60).max() - 1
    return pd.DataFrame({"signal": trend & touched & bounce, "swing_low": swing_low,
                         "short": down & rallied & breaks, "swing_high": h.rolling(5).max(),
                         "caida": fell & long_up & bounce,
                         "super": (off_high <= -0.10) & bounce,
                         "low10": lo.rolling(10).min(),
                         "momentum": momentum}, index=df.index)


KINDS = {  # name: (priority, max stop %, days held at most)
    "super caída": (0, 0.15, 60),
    "caída fuerte": (1, 0.12, 20),
    "retroceso": (2, 0.10, 20),
    "corto": (3, 0.10, 20),
}
MARKET = ("QQQ", "VOO")


def candidates(sig: dict, d, held=(), shorts: bool = False) -> list[tuple]:
    """[(ticker, stop, side, kind)] of the day `d`, the best first: big drops,
    then the strongest of the last 6 months (the weakest for a short). The
    live alerts (signal_engine/swing.py) use this same function."""
    cands = []
    for t, s in sig.items():
        if t in held or d not in s.index:
            continue
        mom = float(np.nan_to_num(s.at[d, "momentum"]))
        row = s.loc[d]
        if t in MARKET and row["super"]:
            cands.append((0, -mom, t, row["low10"] * 0.999, 1, "super caída"))
        elif t not in MARKET and row["caida"]:
            cands.append((1, -mom, t, row["swing_low"] * 0.999, 1, "caída fuerte"))
        elif row["signal"]:
            cands.append((2, -mom, t, row["swing_low"] * 0.999, 1, "retroceso"))
        elif shorts and row["short"]:
            cands.append((3, mom, t, row["swing_high"] * 1.001, -1, "corto"))
    return [(t, stop, side, kind) for _p, _m, t, stop, side, kind in sorted(cands)]


# --------------------------------------------------------------------------- #
# simulation
# --------------------------------------------------------------------------- #
@dataclass
class Trade:
    ticker: str
    entry_day: pd.Timestamp
    entry: float
    stop: float
    target: float
    usd: float
    shares: float
    exit_day: pd.Timestamp | None = None
    exit: float | None = None
    why: str = ""
    side: int = 1                                   # 1 = compra · -1 = corto (short)
    kind: str = "retroceso"

    @property
    def pnl(self) -> float:
        return self.side * self.shares * ((self.exit or self.entry) - self.entry)

    def value(self, px: float) -> float:
        return self.usd + self.side * self.shares * (px - self.entry)


@dataclass
class Result:
    name: str
    days: list = field(default_factory=list)        # (day, value, contributed)
    trades: list = field(default_factory=list)
    fee: float = 0.0                                # share of each deposit the card keeps


def yearly_return(flows: pd.Series, final: float) -> float:
    """What the deposits earned per year, counting WHEN each one came in (the
    rate that turns every deposit into the final value)."""
    paid = flows[flows > 0]
    years = np.array([(flows.index[-1] - d).days / 365.25 for d in paid.index])
    lo, hi = -0.99, 5.0
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if float((paid.to_numpy() * (1 + mid) ** years).sum()) < final else (lo, mid)
    return (lo + hi) / 2


def simulate(data: dict, start: str, end: str | None, aporte: float, base_pct: float,
             base_etf: str, opportunities: bool = True, max_open: int = 3,
             min_pos: float = 20.0, hold_days: int = 20, target_r: float = 2.0,
             name: str = "", shorts: bool = False, fee: float = 0.0) -> Result:
    base = data[base_etf]
    days = base.loc[start:end].index
    sig = {t: signals(df) for t, df in data.items()}
    res = Result(name or "COSECHA", fee=fee)
    shares_base = 0.0
    cash, cash_months = 0.0, []                     # opp. cash and when each part came in
    contributed = 0.0
    open_: list[Trade] = []
    pending: list[tuple] = []                       # (ticker, stop, side, kind) for the next open
    last_month = None
    for i, d in enumerate(days):
        # 1. buy yesterday's signals at today's open
        for t, stop_px, side, kind in pending:
            df = data[t]
            if d not in df.index or len(open_) >= max_open or cash < min_pos:
                continue
            px = df.at[d, "open"] * (1 + side * SLIP)
            risk = min(max(side * (px - stop_px), 0.03 * px), KINDS[kind][1] * px)
            usd = cash / (max_open - len(open_))
            usd = cash if usd < min_pos else usd
            open_.append(Trade(t, d, px, px - side * risk, px + side * target_r * risk,
                               usd, usd / px, side=side, kind=kind))
            cash -= usd
            if cash < 0.01:
                cash, cash_months = 0.0, []
        pending = []
        # 2. contribution on the first trading day of the month
        if d.month != last_month:
            last_month = d.month
            contributed += aporte
            net = aporte * (1 - fee)        # the card's % costs the same now or later
            to_base = net * (base_pct if opportunities else 1.0)
            cash += net - to_base
            if net - to_base > 0:
                cash_months.append([d, net - to_base])
            # cash waiting 3+ months goes to the base
            while cash_months and (d - cash_months[0][0]).days > 92 and cash > 0:
                part = min(cash_months.pop(0)[1], cash)
                cash -= part
                to_base += part
            shares_base += to_base / (base.at[d, "close"] * (1 + SLIP))
        # 3. manage open trades on today's bar
        for tr in list(open_):
            df = data[tr.ticker]
            if d not in df.index:
                continue
            bar = df.loc[d]
            held = int(((df.index > tr.entry_day) & (df.index <= d)).sum())
            exit_px = why = None
            if tr.side == 1 and bar["low"] <= tr.stop:
                exit_px, why = min(bar["open"], tr.stop), "stop"
            elif tr.side == -1 and bar["high"] >= tr.stop:
                exit_px, why = max(bar["open"], tr.stop), "stop"
            elif tr.side == 1 and bar["high"] >= tr.target:
                exit_px, why = max(bar["open"], tr.target), "objetivo"
            elif tr.side == -1 and bar["low"] <= tr.target:
                exit_px, why = min(bar["open"], tr.target), "objetivo"
            elif held >= KINDS[tr.kind][2]:
                exit_px, why = bar["close"], "tiempo"
            if exit_px is not None:
                tr.exit_day, tr.exit, tr.why = d, exit_px * (1 - tr.side * SLIP), why
                back = max(tr.value(tr.exit), 0.0)
                cash += back
                cash_months.append([d, back])
                open_.remove(tr)
                res.trades.append(tr)
        # 4. today's signals (bought tomorrow): ETFs first, then the tightest stop
        if opportunities and len(open_) < max_open and cash >= min_pos:
            held_t = {tr.ticker for tr in open_}
            pending = candidates(sig, d, held_t, shorts)[: max_open - len(open_)]
        # 5. value at the close
        value = cash + shares_base * base.at[d, "close"]
        for tr in open_:
            df = data[tr.ticker]
            px = df.at[d, "close"] if d in df.index else tr.entry
            value += tr.value(px)
        res.days.append((d, value, contributed))
    # close what is still open at the last close (for the stats only)
    for tr in open_:
        tr.exit_day, tr.exit, tr.why = days[-1], data[tr.ticker].loc[:days[-1], "close"].iloc[-1], "abierta"
        res.trades.append(tr)
    return res


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #
def stats(r: Result) -> dict:
    df = pd.DataFrame(r.days, columns=["day", "value", "contributed"]).set_index("day")
    # drawdown of the money's growth, not of the deposits: unit-price method
    flows = df["contributed"].diff().fillna(df["contributed"])
    units, price, prices = 0.0, 1.0, []
    for v, f in zip(df["value"], flows * (1 - r.fee)):
        if units > 0:
            price = (v - f) / units
        units += f / price
        prices.append(price)
    p = pd.Series(prices, index=df.index)
    dd = (p / p.cummax() - 1).min()
    last = df.iloc[-1]
    return {"value": last["value"], "contributed": last["contributed"],
            "profit": last["value"] - last["contributed"], "cagr": yearly_return(flows, last["value"]), "dd": dd}


def money(x: float) -> str:
    return ("+" if x >= 0 else "−") + f"${abs(x):,.0f}"


def report(runs: list[Result], title: str) -> str:
    out = [f"== {title} =="]
    out.append(f"  {'':22}{'aportado':>10}{'vale':>11}{'ganancia':>11}{'al año':>8}{'peor caída':>12}")
    for r in runs:
        s = stats(r)
        out.append(f"  {r.name:22}{s['contributed']:>10,.0f}{s['value']:>11,.0f}"
                   f"{money(s['profit']):>11}{s['cagr']:>7.1%}{s['dd']:>12.1%}")
    return "\n".join(out)


def trades_report(r: Result) -> str:
    tr = [t for t in r.trades if t.why != "abierta"]
    if not tr:
        return "  (sin oportunidades cerradas)"
    pnl = np.array([t.pnl for t in tr])
    pct = np.array([t.side * (t.exit / t.entry - 1) for t in tr])
    out = [f"  oportunidades: {len(tr)} · ganó {np.mean(pnl > 0):.0%} · "
           f"promedio {money(pnl.mean())} ({pct.mean():+.1%}) por trade · total {money(pnl.sum())}"]
    for kind in KINDS:
        part = np.array([t.pnl for t in tr if t.kind == kind])
        if len(part):
            out.append(f"    {kind}: {len(part)} · ganó {np.mean(part > 0):.0%} · "
                       f"promedio {money(part.mean())} · total {money(part.sum())}")
    why = pd.Series([t.why for t in tr]).value_counts()
    out.append("  salidas: " + " · ".join(f"{k} {v}" for k, v in why.items()))
    by_year = pd.Series(pnl, index=[t.exit_day.year for t in tr]).groupby(level=0)
    out.append("  por año: " + " · ".join(f"{y} {money(v.sum())} ({len(v)})"
                                          for y, v in by_year))
    by_t = pd.Series(pnl, index=[t.ticker for t in tr]).groupby(level=0).agg(["sum", "count"])
    by_t = by_t.sort_values("sum", ascending=False)
    show = lambda part: " · ".join(f"{k} {money(x['sum'])} ({int(x['count'])})" for k, x in part.iterrows())
    out.append("  las que más dieron: " + show(by_t.head(6)))
    if len(by_t) > 6:
        out.append("  las que más quitaron: " + show(by_t.iloc[6:].tail(6).iloc[::-1]))
    sizes = np.array([t.usd for t in tr])
    out.append(f"  tamaño de cada posición: promedio ${sizes.mean():,.0f} "
               f"(de ${sizes.min():,.0f} a ${sizes.max():,.0f})")
    return "\n".join(out)


def buy_the_list(data: dict, names, start: str, end: str | None, aporte: float,
                 fee: float, base_etf: str = "QQQ") -> Result:
    """No rule at all: every month the same dollars into EVERY stock of the
    list that trades by then, never sold. The list was written today, knowing
    who went up; if this earns as much as the bot, the list did it, not the rule."""
    days = data[base_etf].loc[start:end].index
    px = pd.DataFrame({t: data[t]["close"] for t in names if t in data}).reindex(days).ffill()
    res = Result("la misma lista, por igual", fee=fee)
    shares, contributed, last_month = np.zeros(px.shape[1]), 0.0, None
    P = px.to_numpy(float)
    for i, d in enumerate(days):
        ok = np.isfinite(P[i])
        if d.month != last_month and ok.any():
            last_month = d.month
            contributed += aporte
            shares[ok] += aporte * (1 - fee) / ok.sum() / (P[i][ok] * (1 + SLIP))
        res.days.append((d, float(shares[ok] @ P[i][ok]), contributed))
    return res


def run_all(data: dict, start: str, end: str | None, aporte: float, base_pct: float,
            base_etf: str, extra: dict | None = None, shorts: bool = False,
            fee: float = 0.0) -> list[Result]:
    """The bot, the two easy ways, and every --comparar ETF bought each month
    (alone in its own data, so the bot never trades it)."""
    others = []
    for t, df in (extra or {}).items():
        part = df.loc[start:end]
        if len(part) < 2:
            continue
        since = part.index[0]
        name = f"solo {t} cada mes" + (f" (desde {since:%Y-%m})"
                                       if since > pd.Timestamp(start) + pd.Timedelta(days=10) else "")
        others.append(simulate({t: df}, start, end, aporte, base_pct, t,
                               opportunities=False, name=name, fee=fee))
    return [
        simulate(data, start, end, aporte, base_pct, base_etf, shorts=shorts, fee=fee,
                 name="COSECHA (bot)" + (" + cortos" if shorts else "")),
        simulate(data, start, end, aporte, base_pct, "QQQ", opportunities=False, fee=fee,
                 name="solo QQQ cada mes"),
        simulate(data, start, end, aporte, base_pct, "VOO", opportunities=False, fee=fee,
                 name="solo VOO cada mes"),
        buy_the_list(data, [t for t in data if t not in ETFS], start, end, aporte, fee),
        simulate({t: data[t] for t in ETFS}, start, end, aporte, base_pct, base_etf,
                 shorts=shorts, fee=fee, name="el bot, solo con ETFs"),
        *others,
    ]


def _curve(r: Result) -> list:
    """[day, value, contributed] at each week's end: enough for a chart."""
    df = pd.DataFrame(r.days, columns=["day", "value", "in"]).set_index("day")
    wk = df.groupby(df.index.to_period("W")).tail(1)
    return [[f"{d:%Y-%m-%d}", round(float(v), 2), round(float(c), 2)]
            for d, v, c in zip(wk.index, wk["value"], wk["in"])]


def as_data(runs: list[Result], title: str) -> dict:
    """One period for the dashboard: every way with its curve, and the bot's
    trades by kind, year and name."""
    bot = runs[0]
    closed = [t for t in bot.trades if t.why != "abierta"]
    total = sum(t.pnl for t in closed)
    group = lambda key: {k: [t for t in closed if key(t) == k] for k in dict.fromkeys(map(key, closed))}
    line = lambda k, ts: {"name": str(k), "n": len(ts), "won": sum(t.pnl > 0 for t in ts) / len(ts),
                          "avg": sum(t.pnl for t in ts) / len(ts), "usd": sum(t.pnl for t in ts)}
    row = lambda t: {"ticker": t.ticker, "kind": t.kind, "in": f"{t.entry_day:%Y-%m-%d}",
                     "out": f"{t.exit_day:%Y-%m-%d}", "entry": t.entry, "exit": t.exit, "stop": t.stop,
                     "target": t.target, "usd": t.usd, "pnl": t.pnl, "why": t.why}
    names = sorted((line(k, v) for k, v in group(lambda t: t.ticker).items()), key=lambda x: -x["usd"])
    return {"title": title, "start": f"{bot.days[0][0]:%Y-%m-%d}", "end": f"{bot.days[-1][0]:%Y-%m-%d}",
            "runs": [{"name": r.name, "since": f"{r.days[0][0]:%Y-%m-%d}",
                      **{k: float(v) if np.isfinite(v) else None for k, v in stats(r).items()}, "curve": _curve(r)} for r in runs],
            "n": len(closed), "won": sum(t.pnl > 0 for t in closed) / len(closed) if closed else None,
            "usd": total, "kinds": [line(k, v) for k, v in group(lambda t: t.kind).items()],
            "years": sorted((line(k, v) for k, v in group(lambda t: t.exit_day.year).items()),
                            key=lambda x: x["name"]),
            "names": names[:8] + [x for x in names[8:][-8:] if x["usd"] < 0],
            "last": [row(t) for t in closed[-12:]][::-1],
            "open": [row(t) for t in bot.trades if t.why == "abierta"]}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--aporte", type=float, default=125.0, help="dólares por mes")
    ap.add_argument("--base", type=float, default=0.0,
                    help="parte que va directo a QQQ sin esperar oportunidad (0–1)")
    ap.add_argument("--comision", type=float, default=3.85,
                    help="%% que cobra cada depósito (tarjeta en Hapi: 3.85)")
    ap.add_argument("--base-etf", default="QQQ", choices=ETFS)
    ap.add_argument("--desde", default="2015-01-01")
    ap.add_argument("--hasta")
    ap.add_argument("--corte", default="2021-01-01",
                    help="prueba justa: la regla debe ganar antes Y después de esta fecha")
    ap.add_argument("--offline", action="store_true", help="usar los CSV ya bajados")
    ap.add_argument("--comparar", default="",
                    help="ETFs para comparar comprándolos cada mes, p.ej. SMH,ARKK,NANC,GOP,BOTZ")
    ap.add_argument("--cortos", action="store_true",
                    help="también apostar a la baja (short) cuando la acción va en tendencia bajista")
    ap.add_argument("--json-out", help="guardar el resultado como datos (dashboard)")
    a = ap.parse_args()

    names = list(ETFS + STOCKS) + watchlist()
    data = load(names, a.offline, required=ETFS)
    wanted = [t.strip().upper() for t in a.comparar.split(",") if t.strip()]
    more = load([t for t in wanted if t not in data], a.offline)
    extra = {t: data.get(t, more.get(t)) for t in wanted if t in data or t in more}
    print(f"\nCOSECHA · hasta ${a.aporte:,.0f} al mes, depositado cuando hay oportunidad "
          f"(comisión {a.comision:g} %) · {a.base:.0%} directo a {a.base_etf} · "
          f"{a.desde} → {a.hasta or 'hoy'}")
    print(f"Vigila {len(data)} nombres: {len(ETFS)} ETFs y {len(data) - len(ETFS)} acciones "
          f"(lista en {LIST_FILE.relative_to(ROOT)})\n")
    fee = a.comision / 100
    full = run_all(data, a.desde, a.hasta, a.aporte, a.base, a.base_etf, extra, a.cortos, fee)
    print(report(full, "TODO EL PERÍODO"))
    print(trades_report(full[0]))
    periods = [as_data(full, "Todo")]
    before = pd.Timestamp(a.corte) - pd.Timedelta(days=1)
    for title, s, e in ((f"PRIMERA MITAD (hasta {before:%Y-%m-%d})", a.desde, f"{before:%Y-%m-%d}"),
                        (f"SEGUNDA MITAD (desde {a.corte})", a.corte, a.hasta)):
        print()
        runs = run_all(data, s, e, a.aporte, a.base, a.base_etf, extra, a.cortos, fee)
        periods.append(as_data(runs, f"{s[:4]}–{e[:4] if e else 'hoy'}"))
        print(report(runs, title))
        print(trades_report(runs[0]))
    print("\nEn papel, con dividendos reinvertidos, la comisión del depósito en todas las "
          "filas, sin comisión por operar y 0.05 % de deslizamiento por lado. "
          "No es consejo financiero.")
    if a.json_out:
        Path(a.json_out).write_text(json.dumps({
            "aporte": a.aporte, "fee": fee, "cortos": a.cortos, "stocks": len(data) - len(ETFS),
            "made": f"{pd.Timestamp.now(tz='America/New_York'):%Y-%m-%d %H:%M}", "periods": periods}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
