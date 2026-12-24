"""Swing trades in stocks, live: the bot watches, the person buys by hand.

The same rules as COSECHA's test (scripts/portafolio.py): big drops, strong
one-day falls and pullbacks that bounce, on the ETFs and the ~130 stocks of
config/portafolio_lista.txt. Only buys, no leverage, 3 positions at most.

  * after the close it looks at every daily candle and says on Discord what it
    would buy at the next open, with the stop, the target and the latest news;
  * at 9:35 it "buys" on paper at that day's open and gives the exact numbers;
  * every 10 minutes it checks the open ones and says SELL as soon as the stop
    or the target is touched, or when its days are over.

The account: the person writes down each deposit, of any size, and the cash is
split between the free places (a third each with nothing open); what a sale
brings back is used again. Before the first deposit every trade is $30. It never places an order. BOT_SWING=off
turns it off. State: data_store/swing.json.
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import re
import sys
import threading
import urllib.parse
import urllib.request
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from .data.holidays import special

log = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[1]
NY = "America/New_York"
MAX_OPEN, SLIP, EVERY_MIN = 3, 0.0005, 10
MIN_POS = 10.0                 # under this a place is too small: fewer, bigger ones
GREEN, RED, YELLOW = 0x2ECC71, 0xE74C3C, 0xF1C40F
WHY = {"super caída": "Todo el mercado cayó 10 % o más desde su máximo del año y empezó a rebotar.",
       "caída fuerte": "Cayó 7 % o más en un día, dentro de una subida larga, y empezó a rebotar.",
       "retroceso": "Viene subiendo, bajó hasta su promedio de 20 días y rebotó."}
# COSECHA's test, 2015 - Dec 2026: how often each kind won
HISTORY = {"super caída": (28, 61), "caída fuerte": (153, 52), "retroceso": (560, 44)}


def _portafolio():
    """scripts/portafolio.py as a module (the scripts folder is no package)."""
    name = "ghost_portafolio"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "portafolio.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


# --------------------------------------------------------------------------- #
# the stock market's clock (ET)
# --------------------------------------------------------------------------- #
def closes_at(day) -> str | None:
    """"16:00", "13:00" on a half day, None when stocks do not trade."""
    if day.weekday() >= 5:
        return None
    s = special(day)
    return "16:00" if s is None else "13:00" if s[0] == "13:15" else None


def _plus(hhmm: str, minutes: int) -> str:
    m = int(hhmm[:2]) * 60 + int(hhmm[3:]) + minutes
    return f"{m // 60:02d}:{m % 60:02d}"


def last_session(now: pd.Timestamp) -> date:
    """The newest day whose candle is finished (20 minutes after its close)."""
    d, close = now.date(), closes_at(now)
    if close is None or now.strftime("%H:%M") < _plus(close, 20):
        d -= timedelta(days=1)
        while closes_at(d) is None:
            d -= timedelta(days=1)
    return d


def in_session(now: pd.Timestamp) -> bool:
    close = closes_at(now)
    return close is not None and "09:35" <= now.strftime("%H:%M") < _plus(close, 20)


# --------------------------------------------------------------------------- #
# Yahoo (the source the bot already uses)
# --------------------------------------------------------------------------- #
def _get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def intraday(ticker: str) -> pd.DataFrame:
    """The last month in 5-minute candles, by the time they open (ET)."""
    res = _get(f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}"
               "?interval=5m&range=1mo&includePrePost=false")["chart"]["result"][0]
    q = res["indicators"]["quote"][0]
    idx = pd.to_datetime(res["timestamp"], unit="s", utc=True).tz_convert(NY)
    return pd.DataFrame({k: q[k] for k in ("open", "high", "low", "close")}, index=idx).dropna()


def headlines(ticker: str, n: int = 2) -> list[str]:
    """The newest headlines (in English). Somebody else's text: cleaned so it
    cannot ping anyone or add links of its own."""
    try:
        d = _get("https://query1.finance.yahoo.com/v1/finance/search?"
                 + urllib.parse.urlencode({"q": ticker, "newsCount": n, "quotesCount": 0}))
        titles = [re.sub(r"https?://\S+|[@<>`*_|~\[\]()#\\]", "", str(x.get("title") or "")) for x in d.get("news") or []]
        return [" ".join(t.split())[:140] for t in titles if t.strip()][:n]
    except Exception:  # noqa: BLE001 - news are never worth the alert
        return []


# --------------------------------------------------------------------------- #
class SwingBot:
    def __init__(self, path: Path | None = None, *, load=None, bars=None, news=None):
        self.path = Path(path or ROOT / "data_store" / "swing.json")
        self._load, self._bars, self._news = load, bars or intraday, news or headlines
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._retry: pd.Timestamp | None = None
        self.busy = self.error = None
        self.state = {"on": True, "usd": 30.0, "scanned": None, "checked": None,
                      "cash": 0.0, "deposits": [],
                      "pending": [], "open": [], "closed": [], "outbox": [], "seq": 0}
        try:
            self.state.update(json.loads(self.path.read_text()))
        except (OSError, ValueError):
            pass

    # -- state ----------------------------------------------------------- #
    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.path)

    def deposit(self, usd: float, day=None) -> None:
        """Money that went into (or, below zero, out of) the account."""
        with self._lock:
            s = self.state
            if not usd or not -1_000_000 <= usd <= 1_000_000:       # also refuses NaN
                raise ValueError("Escribe cuánto metiste, por ejemplo 20.")
            if usd < 0 and -usd > s["cash"] + 0.005:
                raise ValueError(f"Solo hay ${s['cash']:,.2f} sin usar para retirar.")
            s["cash"] = round(max(0.0, s["cash"] + usd), 6)
            s["deposits"].append({"day": str(day or pd.Timestamp.now(tz=NY).date()), "usd": round(float(usd), 2)})
            if s.get("no_cash"):                                    # look again, now it can buy
                s["scanned"], s["no_cash"] = None, False
            self._save()

    def _size(self) -> float:
        """Dollars of the next trade; 0 = no money for one."""
        s, room = self.state, MAX_OPEN - len(self.state["open"])
        if room <= 0:
            return 0.0
        if not s["deposits"]:
            return s["usd"]
        part = s["cash"] / room
        return part if part >= MIN_POS else s["cash"] if s["cash"] >= MIN_POS else 0.0

    def set(self, *, on: bool | None = None) -> None:
        with self._lock:
            if on is not None:
                self.state["on"] = bool(on)
            self._save()

    def view(self) -> dict:
        with self._lock:
            s = {k: v for k, v in self.state.items() if k not in ("outbox", "seq")}
            s = json.loads(json.dumps(s))
        won = [t for t in s["closed"] if t["pnl"] > 0]
        s["total"] = sum(t["pnl"] for t in s["closed"])
        s["won"] = len(won) / len(s["closed"]) if s["closed"] else None
        s["n"], s["closed"] = len(s["closed"]), s["closed"][-40:][::-1]
        mine = [t for t in s["open"] if t.get("mine")]
        s["put"] = sum(d["usd"] for d in s["deposits"])
        s["value"] = s["cash"] + sum(t["usd"] * t["last"] / t["entry"] for t in mine)
        s["deposits"] = s["deposits"][-12:][::-1]
        with self._lock:
            s["size"] = self._size()
        return {**s, "max_open": MAX_OPEN, "busy": self.busy, "error": self.error}

    def _say(self, title: str, text: str, color: int) -> None:
        self.state["seq"] += 1
        self.state["outbox"].append({"title": title, "text": text, "color": color,
                                     "key": f"swing:{self.state['seq']}"})

    def drain(self) -> list[dict]:
        """The messages waiting to be sent."""
        with self._lock:
            out, self.state["outbox"] = self.state["outbox"], []
            if out:
                self._save()
            return out

    # -- when ------------------------------------------------------------ #
    def job(self, now: pd.Timestamp) -> str | None:
        s = self.state
        if not s["on"] or (self._retry is not None and now < self._retry):
            return None
        if in_session(now):
            if not (s["open"] or s["pending"]):
                return None
            last = pd.Timestamp(s["checked"]) if s["checked"] else None
            return "check" if last is None or now - last >= pd.Timedelta(minutes=EVERY_MIN) else None
        # nothing in the last minutes before an open: there would be no time to read it
        if closes_at(now) and "09:20" <= now.strftime("%H:%M") < closes_at(now):
            return None
        return "scan" if s["scanned"] != last_session(now).isoformat() else None

    def tick(self, now=None) -> None:
        """Called every few seconds: starts the work that is due in a thread,
        so the futures bot never waits for it."""
        now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC")).tz_convert(NY)
        if self._thread is not None and self._thread.is_alive():
            return
        what = self.job(now)
        if what:
            self._thread = threading.Thread(target=self.run, args=(what, now), daemon=True)
            self._thread.start()

    def run(self, what: str, now: pd.Timestamp) -> None:
        self.busy = what
        try:
            (self.scan if what == "scan" else self.check)(now)
            self.error = self._retry = None
        except Exception as exc:  # noqa: BLE001 - try again later
            log.warning("swing %s failed (%s: %s)", what, type(exc).__name__, exc)
            self.error = f"{type(exc).__name__}: {exc}"[:200]
            self._retry = now + pd.Timedelta(minutes=10)
        finally:
            self.busy = None

    def test(self, now=None) -> None:
        """The "Probar" button: a real price and a message, and if the market
        is not open, the whole search again."""
        now = pd.Timestamp(now or pd.Timestamp.now(tz="UTC")).tz_convert(NY)
        b = self._bars("QQQ")                                   # raises if Yahoo does not answer
        with self._lock:
            self._say("✅ Prueba del bot de acciones",
                      f"Yahoo responde: QQQ ${float(b['close'].iloc[-1]):,.2f} ({b.index[-1]:%d-%m %H:%M}, hora de NY). "
                      "Si lees esto, los avisos te llegan aquí.", 0x3498DB)
            self.state["scanned"], self._retry = None, None
            self._save()

    # -- after the close: what to buy tomorrow ----------------------------- #
    def scan(self, now: pd.Timestamp) -> None:
        P = _portafolio()
        day = last_session(now)
        with self._lock:
            if not self._size():                               # nothing could be bought
                self.state.update(pending=[], scanned=day.isoformat(), found=None,
                                  no_cash=len(self.state["open"]) < MAX_OPEN)
                return self._save()
        names = [*P.ETFS, *P.STOCKS, *P.watchlist()]
        data = self._load(names) if self._load else P.load(names, offline=False)
        d = pd.Timestamp(day)
        fresh = {t: df for t, df in data.items() if d in df.index}
        if len(fresh) < max(1, len(set(names)) // 2):
            raise RuntimeError(f"Yahoo todavía no tiene las velas del {day}")
        sig = {t: P.signals(df.loc[:d]) for t, df in fresh.items()}
        with self._lock:
            s = self.state
            size = self._size()
            room = MAX_OPEN - len(s["open"])
            if s["deposits"] and size:
                room = min(room, int(s["cash"] / size + 1e-6))
            found = P.candidates(sig, d, {t["ticker"] for t in s["open"]})
            picks = []
            for t, stop, _side, kind in found[:max(0, room)]:
                px = float(fresh[t].at[d, "close"])
                risk = min(max(px - float(stop), 0.03 * px), P.KINDS[kind][1] * px)
                picks.append({"ticker": t, "kind": kind, "seen": day.isoformat(), "close": px,
                              "low": float(stop), "stop": px - risk, "target": px + 2 * risk})
        for p in picks:
            p["news"] = self._news(p["ticker"])
        with self._lock:
            s["pending"], s["scanned"], s["found"] = picks, day.isoformat(), len(found)
            s["looked"] = len(fresh)
            for p in picks:
                self._say(*self._buy_text(p, size), YELLOW)
            if not picks:                                      # so silence never looks like a failure
                self._say("🔎 Acciones · hoy no hay compra",
                          f"Revisé {len(fresh)} acciones y ETFs con el cierre del {day:%d-%m} y ninguna cumple las reglas. "
                          "Vuelvo a mirar después del próximo cierre.", 0x95A5A6)
            self._save()

    @staticmethod
    def _numbers(entry, stop, target, usd) -> str:
        return (f"• Vende si **baja** a **${stop:,.2f}** ({stop / entry - 1:+.1%}): pierdes ~${usd * (1 - stop / entry):,.2f}\n"
                f"• Vende si **sube** a **${target:,.2f}** ({target / entry - 1:+.1%}): ganas ~${usd * (target / entry - 1):,.2f}")

    def _buy_text(self, p: dict, usd: float) -> tuple[str, str]:
        P = _portafolio()
        n, won = HISTORY[p["kind"]]
        news = "\n".join(f"📰 {t}" for t in p["news"])
        return (f"🟡 Posible compra · {p['ticker']} · en la próxima apertura",
                f"**{p['kind'].capitalize()}.** {WHY[p['kind']]}\n"
                f"Cerró en ${p['close']:,.2f}. Con **${usd:,.2f}**, más o menos:\n"
                + self._numbers(p["close"], p["stop"], p["target"], usd)
                + f"\n• Si no toca ninguno, se vende a los {P.KINDS[p['kind']][2]} días de mercado.\n"
                f"En la prueba, este tipo ganó {won} de cada 100 ({n} trades).\n"
                + (news + "\n" if news else "")
                + f"Mira las noticias antes de comprar: https://finance.yahoo.com/quote/{p['ticker']}/news")

    # -- while the market is open ------------------------------------------ #
    def check(self, now: pd.Timestamp) -> None:
        P = _portafolio()
        with self._lock:
            pending, opened = list(self.state["pending"]), list(self.state["open"])
        bars = {t: self._bars(t) for t in {x["ticker"] for x in pending + opened}}
        today = now.normalize()
        with self._lock:
            s = self.state
            for p in pending:
                b = bars[p["ticker"]]
                b = b[b.index >= today]
                if b.empty:
                    continue                                   # not trading yet: next time
                s["pending"].remove(p)
                if last_session(today) != date.fromisoformat(p["seen"]):
                    continue                                   # an old signal (the Mac was off)
                usd, mine = self._size(), bool(s["deposits"])
                if not usd:
                    continue
                px = float(b["open"].iloc[0]) * (1 + SLIP)
                risk = min(max(px - p["low"], 0.03 * px), P.KINDS[p["kind"]][1] * px)
                t = {"ticker": p["ticker"], "kind": p["kind"], "in": b.index[0].isoformat(), "entry": px,
                     "stop": px - risk, "target": px + 2 * risk, "usd": usd, "mine": mine, "days": P.KINDS[p["kind"]][2],
                     "seen": None, "last": px}
                if mine:
                    s["cash"] = max(0.0, s["cash"] - usd)
                s["open"].append(t)
                opened.append(t)
                self._say(f"🟢 Compra · {t['ticker']} · ${px:,.2f}",
                          f"El bot la compró en papel con ${t['usd']:,.2f}. Números finales:\n"
                          + self._numbers(px, t["stop"], t["target"], t["usd"])
                          + "\nSi ya está lejos de ese precio, mejor no la persigas.", GREEN)
            for t in opened:
                self._follow(t, bars[t["ticker"]], now)
            s["checked"] = now.isoformat()
            self._save()

    def _follow(self, t: dict, b: pd.DataFrame, now: pd.Timestamp) -> None:
        since = pd.Timestamp(t["seen"] or t["in"])
        b = b[(b.index >= since) & (b.index >= pd.Timestamp(t["in"]))]
        for ts, o, h, lo, c in zip(b.index, b["open"], b["high"], b["low"], b["close"]):
            if not 0.6 < c / t["last"] < 1.7:                  # a split, not a move: never sell on it
                if not t.get("odd"):
                    t["odd"] = True
                    self._say(f"⚠ Revisa {t['ticker']}", "Su precio cambió de golpe (puede ser un split). "
                              "El bot no la vende solo: mírala en tu app.", YELLOW)
                return
            t["seen"], t["last"] = ts.isoformat(), float(c)    # this candle is read again: it may still move
            if lo <= t["stop"]:
                return self._sell(t, min(o, t["stop"]) * (1 - SLIP), "stop", ts)
            if h >= t["target"]:
                return self._sell(t, max(o, t["target"]) * (1 - SLIP), "objetivo", ts)
        day, held = pd.Timestamp(t["in"]).date(), 0
        while day < now.date():
            day += timedelta(days=1)
            held += closes_at(day) is not None
        t["held"] = held
        if held > t["days"] or (held == t["days"] and now.strftime("%H:%M") >= _plus(closes_at(now), -15)):
            self._sell(t, t["last"] * (1 - SLIP), "tiempo", now)

    def _sell(self, t: dict, px: float, why: str, ts) -> None:
        pnl = t["usd"] * (px / t["entry"] - 1)
        self.state["open"].remove(t)
        if t.get("mine"):
            self.state["cash"] += t["usd"] + pnl
        self.state["closed"].append({k: t[k] for k in ("ticker", "kind", "in", "entry", "usd")}
                                    | {"out": ts.isoformat(), "exit": px, "why": why, "pnl": pnl})
        say = {"stop": "Tocó el stop.", "objetivo": "¡Llegó al objetivo!", "tiempo": "Se cumplió su tiempo."}[why]
        done = self.state["closed"]
        self._say(f"{'✅' if pnl > 0 else '🔴'} Vende · {t['ticker']} · {'+' if pnl >= 0 else '−'}${abs(pnl):,.2f}",
                  f"{say} Entró a ${t['entry']:,.2f} y sale a ${px:,.2f} ({px / t['entry'] - 1:+.1%}).\n"
                  f"En papel van {len(done)} trades: {'+' if (x := sum(c['pnl'] for c in done)) >= 0 else '−'}${abs(x):,.2f}.",
                  GREEN if pnl > 0 else RED)


def enabled() -> bool:
    return os.environ.get("BOT_SWING", "on").strip().lower() not in ("off", "0", "false", "no")
