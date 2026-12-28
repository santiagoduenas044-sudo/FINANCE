"""The saved backtests as a PDF, easier to read than the dashboard's tables.

First every set up side by side (each on its own line, never added together)
and year by year; then one page per set up: its curve, its falls, each year,
each month and each hour of entry. Built with matplotlib, like record_pdf.
"""
from __future__ import annotations

import io
import re
import textwrap
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from .cuando import cuts
from .record_pdf import BAD, GOOD, INK, INK2, INK3, NY, RULE, _ny, _usd

LINE = "#2a62c9"                      # the curve: neither profit nor loss
TINT_GOOD, TINT_BAD = (21, 128, 61), (220, 38, 38)
L, R = 0.07, 0.93                     # page margins
MONTHS = ("Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic")
EXITS = {"TP1": "Objetivo", "TP2": "Objetivo", "STOP": "Stop o entrada asegurada",
         "EOD": "Cierre del día", "INVALIDATION": "Invalidado", "VUELVE": "El movimiento se devolvió", "EXPIRED": "Vencido"}
FONTS = Path(__file__).with_name("fonts")


# --------------------------------------------------------------------------- #
# numbers
# --------------------------------------------------------------------------- #
def pick(runs: list[dict], like: str | None = None) -> list[str]:
    """The ids to compare: the newest run of each set up over the same dates.
    Runs of the old engine only when there is nothing else. `runs` comes newest
    first. A set up that trades at night starts a day before the others, so a
    few days of difference are the same period. `like` = the period of that run."""
    ok = [r for r in runs if (r.get("total") or {}).get("n") and (r.get("meta") or {}).get("start")]
    ref = next((r for r in ok if r["id"] == like), None)
    ok = ([r for r in ok if (r["meta"].get("engine") or 1) >= 2] or ok) if ref is None else \
        [r for r in ok if (r["meta"].get("engine") or 1) == (ref["meta"].get("engine") or 1)]

    def near(a, b):
        return all(abs((pd.Timestamp(a["meta"][k]) - pd.Timestamp(b["meta"][k])).days) <= 7
                   for k in ("start", "end")) and a["meta"].get("symbol") == b["meta"].get("symbol")
    best: list[str] = []
    for ref in [ref] if ref is not None else ok:
        seen, ids = set(), []
        for r in ok:
            if near(ref, r) and r["meta"].get("strategy") not in seen:
                seen.add(r["meta"].get("strategy"))
                ids.append(r["id"])
        if len(ids) > len(best):
            best = ids
    return best


def numbers(run: dict) -> dict:
    """What the pages show of one run, in dollars of its position."""
    m, t = run["meta"], run["total"]
    pv = m.get("point_value") or 1.0
    eq = pd.DataFrame(run["equity"])
    when = pd.to_datetime(eq["t"], utc=True, format="ISO8601").dt.tz_convert(NY).dt.tz_localize(None)
    cum = eq["cum_pts"].to_numpy(float) * pv
    usd = pd.Series(np.diff(cum, prepend=0.0), index=pd.DatetimeIndex(when))
    start, end = pd.Timestamp(m["start"]), pd.Timestamp(m["end"])
    span = pd.period_range(start, end, freq="M")
    by_month = usd.groupby(usd.index.to_period("M")).sum().reindex(span, fill_value=0.0)
    peak = np.maximum.accumulate(np.maximum(cum, 0.0))
    fall = cum - peak
    low = int(fall.argmin())
    top = int(np.flatnonzero(cum[:low + 1] == peak[low])[-1]) if (cum[:low + 1] == peak[low]).any() else 0
    losing = streak = 0
    for v in usd:
        streak = streak + 1 if v <= 0 else 0
        losing = max(losing, streak)
    label, _, name = str(m.get("strategy") or "").partition(" · ")
    contracts = re.match(r"\s*(\d+)\s*(\S+)", str(m.get("position") or ""))
    return {"name": name or label, "label": label if name else "", "meta": m, "when": when, "cum": cum,
            "fall": fall, "usd": usd, "total": float(cum[-1]), "n": t["n"], "wr": t["wr"], "pf": t.get("pf"),
            "avg": float(cum[-1]) / t["n"], "dd": float(fall.min()),
            "dd_from": when.iloc[top], "dd_to": when.iloc[low],
            "month": float(cum[-1]) / max((end - start).days / 30.44, 1.0),
            "last12": float(usd[usd.index > end + pd.Timedelta(days=1) - pd.DateOffset(years=1)].sum()),
            "short": (end - start).days < 360,
            "by_month": by_month, "by_year": by_month.groupby(by_month.index.year).sum(),
            "months_up": float((by_month > 0).mean()), "losing": losing,
            "cuts": run.get("cuts") or cuts(run, None),
            "hours": {h: s["pts"] * pv for h, s in (run.get("by_hour") or {}).items() if s},
            "exits": run.get("exits") or {}, "old": (m.get("engine") or 1) < 2,
            "contracts": (int(contracts[1]), contracts[2]) if contracts else None}


# --------------------------------------------------------------------------- #
# drawing
# --------------------------------------------------------------------------- #
def _page_class():
    """A Figure that writes its own texts and color cells straight to the PDF.
    There are ~10,000 of them in 16 years of 12 set ups, and one matplotlib
    object for each took most of the time."""
    from matplotlib.colors import to_rgba
    from matplotlib.figure import Figure
    from matplotlib.font_manager import FontProperties
    from matplotlib.path import Path as Shape
    from matplotlib.transforms import Affine2D
    fonts: dict = {}
    widths: dict = {}
    square = Shape.unit_rectangle()

    def font(size, weight, plain):
        key = (size, weight, plain)
        if key not in fonts:                 # the second family only for what Geist lacks
            fonts[key] = FontProperties(family=["Geist PDF"] if plain else ["Geist PDF", "DejaVu Sans"],
                                        size=size, weight=weight)
        return fonts[key]

    class Page(Figure):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.cells, self.words = [], []
            self.patch.set_visible(False)             # it would cover the cells; paper is white

        def text(self, x, y, s, fontsize=8, color=INK, ha="left", weight="normal"):
            self.words.append((x, y, str(s), fontsize, color, ha, weight))

        def cell(self, x, y, w, h, color):
            self.cells.append((x, y, w, h, color))

        def draw(self, renderer):
            W, H = self.bbox.width, self.bbox.height
            for x, y, w, h, color in self.cells:
                gc = renderer.new_gc()
                gc.set_linewidth(0)
                renderer.draw_path(gc, square, Affine2D().scale(w * W, h * H).translate(x * W, y * H), to_rgba(color))
                gc.restore()
            super().draw(renderer)
            for x, y, s, size, color, ha, weight in self.words:
                if not s:
                    continue
                prop, left = font(size, weight, s.isascii() or all(ord(c) < 0x250 or c in "−·×…" for c in s)), x * W
                if ha != "left":
                    key = (s, size, weight)
                    if key not in widths:
                        widths[key] = renderer.get_text_width_height_descent(s, prop, False)[0]
                    left -= widths[key] * (1 if ha == "right" else 0.5)
                gc = renderer.new_gc()
                gc.set_foreground(color)
                renderer.draw_text(gc, left, y * H, s, prop, 0)
                gc.restore()
    return Page


def _pf(v) -> str:
    return "—" if v is None or not np.isfinite(v) else f"{v:.2f}"


def _k(v: float) -> str:
    """Short dollars for small cells: +12.3k."""
    a = abs(v)
    s = "+" if v >= 0 else "−"
    return "0" if a < 0.5 else f"{s}{a:,.0f}" if a < 1000 else f"{s}{a / 1000:.1f}k"


def _col(v: float) -> str:
    return GOOD if v > 0 else BAD if v < 0 else INK3


def _date(d) -> str:
    return f"{d.day} {MONTHS[d.month - 1].lower()} {d.year}"


def _rule(fig, y, x0=L, x1=R, color=RULE, w=0.6):
    from matplotlib.lines import Line2D
    fig.add_artist(Line2D([x0, x1], [y, y], transform=fig.transFigure, color=color, linewidth=w))


def _rect(fig, x, y, w, h, color):
    fig.cell(x, y, w, h, color)


def _tint(v: float, top: float):
    """A cell's background: the stronger the month, the stronger the color."""
    if not v or not top:
        return "#f5f6f8"
    a = 0.08 + 0.42 * min(1.0, abs(v) / top)
    return tuple((255 * (1 - a) + c * a) / 255 for c in (TINT_GOOD if v > 0 else TINT_BAD))


def _head(fig, title, sub, tag=""):
    fig.text(L, 0.945, title, fontsize=21, weight="bold", color=INK)
    if tag:
        fig.text(R, 0.945, tag, fontsize=11, color=INK3, ha="right")
    fig.text(L, 0.924, sub, fontsize=9, color=INK2)


def _foot(fig, page, made):
    _rule(fig, 0.042)
    fig.text(L, 0.026, f"Prueba con datos del pasado: no promete lo que viene · {made}", fontsize=7, color=INK3)
    fig.text(R, 0.026, str(page), fontsize=8, color=INK3, ha="right")


def _section(fig, y, title, note="", x=L):
    fig.text(x, y, title, fontsize=11, weight="bold", color=INK)
    if note:
        fig.text(x, y - 0.0145, note, fontsize=7.5, color=INK3)


def _axes(fig, box, money=True):
    ax = fig.add_axes(box)
    for s in ("top", "right", "left"):
        ax.spines[s].set_visible(False)
    ax.spines["bottom"].set_color(RULE)
    ax.tick_params(colors=INK3, labelsize=7.5, length=0)
    ax.set_axisbelow(True)
    if money:
        ax.grid(axis="y", color=RULE, linewidth=0.5)
        ax.yaxis.set_major_formatter(lambda v, _p: "$0" if abs(v) < 1e-9 else
                                     f"{'−' if v < 0 else ''}${abs(v) / 1000:,.0f}k" if abs(v) >= 1000
                                     else f"{'−' if v < 0 else ''}${abs(v):,.0f}")
    return ax


def _bars(fig, box, labels, vals):
    """Vertical bars from zero, green up and red down, each with its amount."""
    ax = _axes(fig, box, money=False)
    vals = [float(v) for v in vals]
    ax.bar(range(len(vals)), vals, width=min(0.62, 0.09 * len(vals) + 0.1), color=[_col(v) for v in vals])
    ax.axhline(0, color=INK3, linewidth=0.7)
    ax.spines["bottom"].set_visible(False)
    ax.set_yticks([])
    ax.set_xticks(range(len(vals)), labels)
    ax.set_xlim(-0.6, max(len(vals), 4) - 0.4)
    big = max([abs(v) for v in vals] or [1.0]) or 1.0
    lo, hi = min(0.0, *vals), max(0.0, *vals)
    ax.set_ylim(lo - big * (0.24 if lo < 0 else 0.03), hi + big * 0.2)
    size = 7.5 if len(vals) <= 9 else 5.2 if len(vals) > 14 else 6.5
    for i, v in enumerate(vals):
        ax.annotate(_k(v), (i, v), xytext=(0, 3 if v >= 0 else -3), textcoords="offset points",
                    ha="center", va="bottom" if v >= 0 else "top", fontsize=size, color=INK2)


def _compare(fig, S):
    m = S[0]["meta"]
    _head(fig, "Comparación de set ups",
          f"{m['symbol']} · {_date(pd.Timestamp(m['start']))} al {_date(pd.Timestamp(m['end']))} · "
          f"{m.get('position') or ''} · en dólares, con comisiones y deslizamiento")
    x = {"bar": 0.30, "net": 0.485, "mon": 0.565, "l12": 0.665, "pf": 0.73, "wr": 0.79, "dd": 0.875, "n": R}
    y = 0.885
    for k, t in (("net", "Ganancia"), ("mon", "Por mes"), ("l12", "Últ. 12 meses"), ("pf", "Factor"),
                 ("wr", "Acierto"), ("dd", "Peor caída"), ("n", "Trades")):
        fig.text(x[k], y, t, fontsize=7.5, color=INK3, ha="right")
    fig.text(L, y, "Set up", fontsize=7.5, color=INK3)
    _rule(fig, y - 0.009, color=INK3)
    top = max(abs(s["total"]) for s in S) or 1.0
    step = min(0.036, 0.66 / len(S))
    y -= 0.009
    for s in S:
        y -= step
        mid = y + step * 0.47
        fig.text(L, mid + 0.0015, s["name"], fontsize=9, weight="bold", color=INK)
        fig.text(L, mid - 0.0105, s["label"], fontsize=7, color=INK3)
        _rect(fig, x["bar"], mid, 0.10 * abs(s["total"]) / top, 0.008, _col(s["total"]))
        for k, t, c, b in (("net", _usd(s["total"]), _col(s["total"]), True), ("mon", _usd(s["month"]), INK2, False),
                           ("l12", "—" if s["short"] else _usd(s["last12"]), INK3 if s["short"] else _col(s["last12"]), False),
                           ("pf", _pf(s["pf"]), INK, False), ("wr", f"{s['wr']:.0%}", INK2, False),
                           ("dd", _usd(s["dd"]), INK2, False), ("n", f"{s['n']:,}", INK2, False)):
            fig.text(x[k], mid - 0.002, t, fontsize=8.5, color=c, ha="right", weight="bold" if b else "normal")
        _rule(fig, y)
    y -= 0.03
    _section(fig, y, "Cómo leerlo")
    for a, b in (("Factor", "Dólares ganados por cada dólar perdido. Menos de 1.00 pierde; cerca de 1.00 casi no gana."),
                 ("Peor caída", "Lo más que bajó desde su mejor momento. La cuenta tiene que poder aguantarla."),
                 ("Últ. 12 meses", "Dice si todavía funciona, o si lo ganado viene de años anteriores."),
                 ("Ojo", "No se suman: son versiones parecidas, y muchas veces ganan o pierden los mismos días.")):
        y -= 0.02 if a != "Factor" else 0.022
        fig.text(L, y, a, fontsize=8, weight="bold", color=INK2)
        fig.text(L + 0.115, y, b, fontsize=8, color=INK2)


VERDICTS = {"base": ("Referencia", INK3), "mejora": ("Mejora", GOOD), "suerte": ("Puede ser suerte", INK2),
            "igual": ("Casi igual", INK2), "peor": ("Peor", BAD)}


def _improve(fig, r):
    """The cover of Backtest > Mejorar: every change and every mix."""
    d = lambda k: _date(pd.Timestamp(r[k]))                                   # noqa: E731
    _head(fig, "Mejorar TENDENCIA", f"{d('start')} al {d('end')} · 5 MNQ · en dólares, con comisiones y deslizamiento")

    def table(y, title, first, rows, extra):
        _section(fig, y, title)
        y -= 0.024
        xs = (0.52, 0.62, 0.70, 0.80)
        for x, t in zip(xs, ("Ganancia", "Peor caída", "Años en +", extra[0])):
            fig.text(x, y, t, fontsize=7.5, color=INK3, ha="right")
        fig.text(L, y, first, fontsize=7.5, color=INK3)
        _rule(fig, y - 0.008, color=INK3)
        y -= 0.008
        for x in rows:
            y -= 0.031
            fig.text(L, y + 0.016, x["name"], fontsize=9, weight="bold", color=INK)
            fig.text(L, y + 0.0055, x["about"], fontsize=6.8, color=INK3)
            word, color = VERDICTS[x["verdict"]]
            for at, t, c in zip((*xs, R), (_usd(x["net"]), _usd(-x["dd"]), f"{x['won']} de {len(x['years'])}", extra[1](x), word),
                                (_col(x["net"]), INK2, INK2, INK2, color)):
                fig.text(at, y + 0.0105, t, fontsize=8.5, color=c, ha="right")
            _rule(fig, y)
        return y
    y = table(0.885, "Un cambio a la vez", "Cambio", r["changes"],
              (f"Pasa Apex {r['account']}", lambda x: f"{x['apex']['pass']:.0%} con {x['apex']['mnq']}"))
    fig.text(L, y - 0.016, "Pasa Apex: comprando una evaluación cada día, con el número de MNQ que más pasa. "
             "Mejora: gana más por cada dólar que cae en las dos mitades", fontsize=7, color=INK3)
    fig.text(L, y - 0.027, "del periodo y es difícil que sea suerte.", fontsize=7, color=INK3)
    m, y = r["mix"], y - 0.06
    if m.get("error"):
        _section(fig, y, "Mezclada con el FVG 15 VWAP", m["error"])
        return
    y = table(y, "Mezclada con el FVG 15 VWAP (Set up 10)", "Mezcla", m["rows"],
              ("Meses en +", lambda x: f"{x['months']:.0%}"))
    _grid(fig, y - 0.03, [(x["name"], "", x["years"]) for x in m["rows"]],
          sorted({k for x in m["rows"] for k in x["years"]}), step=0.022, size=7)


def _by_hand(fig, r):
    """Orders placed by hand: what being late costs, and the accounts."""
    h = r["hand"]
    _head(fig, "Poniendo tú las órdenes", "Set up 30 (TENDENCIA con stop de 0.25 %) · en dólares, con comisiones y deslizamiento")
    y = 0.885
    _section(fig, y, "Si entras y sales tarde", "5 MNQ. El stop ya está puesto en la cuenta, así que ese no se retrasa.")
    y -= 0.04
    for x, t in ((0.50, "Ganancia"), (0.64, "Peor caída"), (0.76, "Años en +"), (R, "De la original")):
        fig.text(x, y, t, fontsize=7.5, color=INK3, ha="right")
    _rule(fig, y - 0.008, color=INK3)
    y -= 0.008
    base = h["late"][0]["net"] or 1.0
    for x in h["late"]:
        y -= 0.026
        fig.text(L, y + 0.009, "Al instante" if not x["late"] else f"{x['late']} min tarde", fontsize=9, weight="bold", color=INK)
        for at, t, c in ((0.50, _usd(x["net"]), _col(x["net"])), (0.64, _usd(-x["dd"]), INK2),
                         (0.76, f"{x['won']} de {len(x['years'])}", INK2), (R, f"{x['net'] / base:.0%}" if base > 0 else "—", INK2)):
            fig.text(at, y + 0.009, t, fontsize=8.5, color=c, ha="right")
        _rule(fig, y)
    y -= 0.036
    _section(fig, y, "De cada 100 cuentas, cuántas llegan a un primer retiro, y en cuántos días",
             "TENDENCIA, con órdenes puestas 1 minuto después del aviso. Los días son los normales, desde que la compras, y solo de las que llegan.")
    y -= 0.04
    sizes = [x["mnq"] for x in h["accounts"][0]["sizes"]]
    xs = np.linspace(0.62, R, len(sizes))
    for x, n in zip(xs, sizes):
        fig.text(x, y, f"{n} MNQ", fontsize=7.5, color=INK3, ha="right")
    _rule(fig, y - 0.008, color=INK3)
    y -= 0.008
    for a in h["accounts"]:
        y -= 0.0365
        fig.text(L, y + 0.0235, a["who"], fontsize=9, weight="bold", color=INK)
        fig.text(L, y + 0.0125, f"{a['name']} · {a['note']}", fontsize=7, color=INK3)
        for x, z in zip(xs, a["sizes"]):
            fig.text(x, y + 0.0235, f"{100 * z['paid']:.0f}", fontsize=10, color=INK, ha="right", weight="bold")
            fig.text(x, y + 0.0132, f"{z['wait']:.0f} días" if z["wait"] else "—", fontsize=7, color=INK2, ha="right")
            if z["passed"] is not None:
                fig.text(x, y + 0.0045, f"pasan {100 * z['passed']:.0f}", fontsize=6.3, color=INK3, ha="right")
        _rule(fig, y)
    y -= 0.02
    for a in {a["name"]: a["about"] for a in h["accounts"]}.items():
        for part in textwrap.wrap(f"{a[0]}: {a[1]}", 128):
            fig.text(L, y, part, fontsize=7, color=INK3)
            y -= 0.011
    for s in ("Las reglas salen de la captura y de páginas de Apex y Topstep que no siempre coinciden: confírmalas antes de pagar.",
              "No todas piden lo mismo para el primer retiro: compáralas sabiendo que la instantánea paga desde $500.",
              "No cuenta lo que cobra la empresa ni los requisitos que la captura no explica. En la realidad llegan menos."):
        fig.text(L, y, s, fontsize=7, color=INK3)
        y -= 0.011


def _years(fig, S):
    _head(fig, "Año por año", "Ganancia de cada set up en cada año, en dólares · más color = más ganó o perdió")
    years = sorted({y for s in S for y in s["by_year"].index})
    top = max(abs(v) for s in S for v in s["by_year"]) or 1.0
    x0, x1 = 0.29, R
    w = (x1 - x0) / (len(years) + (1 if len(years) <= 12 else 2))
    size = 8.5 if len(years) <= 8 else 6.5 if len(years) <= 12 else 5
    y = 0.885
    for i, yr in enumerate(years):
        fig.text(x0 + w * (i + 0.5), y, str(yr), fontsize=size, color=INK3, ha="center")
    fig.text(x1, y, "Años en +", fontsize=min(size, 7.5), color=INK3, ha="right")
    step = min(0.036, 0.72 / len(S))
    y -= 0.008
    for s in S:
        y -= step
        mid = y + step * 0.47
        fig.text(L, mid + 0.0015, s["name"], fontsize=9, weight="bold", color=INK)
        fig.text(L, mid - 0.0105, s["label"], fontsize=7, color=INK3)
        for i, yr in enumerate(years):
            v = float(s["by_year"].get(yr, 0.0))
            _rect(fig, x0 + w * i + 0.0015, y + 0.0012, w - 0.003, step - 0.0024, _tint(v, top))
            fig.text(x0 + w * (i + 0.5), mid - 0.002, _k(v), fontsize=size, color=INK, ha="center")
        fig.text(x1, mid - 0.002, f"{int((s['by_year'] > 0).sum())} de {len(s['by_year'])}", fontsize=8.5,
                 color=INK2, ha="right")
    ends = [pd.Timestamp(S[0]["meta"][k]) for k in ("start", "end")]
    fig.text(L, y - 0.022, f"El primer año empieza el {_date(ends[0])} y el último llega hasta el {_date(ends[1])}.",
             fontsize=7.5, color=INK3)


def _grid(fig, y, rows, cols, x0=0.29, step=0.036, size=8.5):
    """Colored cells: rows = [(name, small text, {column: dollars})]; returns
    where it ends. The last column says how many cells of the row won."""
    top = max([abs(v) for r in rows for v in r[2].values()] or [1.0]) or 1.0
    w = (R - x0) / (len(cols) + 1)
    for i, c in enumerate(cols):
        fig.text(x0 + w * (i + 0.5), y, str(c), fontsize=min(size, 8), color=INK3, ha="center")
    fig.text(R, y, "En +", fontsize=7.5, color=INK3, ha="right")
    y -= 0.008
    for name, small, vals in rows:
        y -= step
        mid = y + step * 0.47
        if small:
            fig.text(L, mid + 0.0015, name, fontsize=9, weight="bold", color=INK)
            fig.text(L, mid - 0.0105, small, fontsize=7, color=INK3)
        else:
            fig.text(L, mid - 0.003, name, fontsize=size, color=INK2)
        for i, c in enumerate(cols):
            if c not in vals:
                continue
            _rect(fig, x0 + w * i + 0.0015, y + 0.001, w - 0.003, step - 0.002, _tint(vals[c], top))
            fig.text(x0 + w * (i + 0.5), mid - 0.003, _k(vals[c]), fontsize=size, color=INK, ha="center")
        fig.text(R, mid - 0.003, f"{sum(v > 0 for v in vals.values())} de {len(vals)}", fontsize=8,
                 color=INK2, ha="right")
    return y


NOTES = {
    "hora": ("Hora por hora", "Según la hora de entrada (Nueva York) · 10h = de 10:00 a 10:59"),
    "dia": ("Día de la semana", ""), "lado": ("Compras y ventas", ""),
    "movimiento": ("Cuánto se movía el mercado", "Tamaño de las velas al entrar, en tres grupos iguales"),
    "objetivo": ("Con otros objetivos", "Las mismas entradas con el objetivo a 1, 1.5, 2… veces el stop · Plan = como opera hoy"),
    "salida": ("Cómo salen", "Asegurado = el stop ya estaba en la entrada o mejor · Cierre = fin del día o tiempo · Stop = pérdida completa"),
    "stop": ("Con otro tamaño de stop", "Las mismas entradas y el mismo objetivo, con el stop a 0.5, 0.75, 1.25… veces su distancia"),
    "manejo": ("Moviendo el stop", "Fijo = nunca · Entr. ½ / 1 = a la entrada tras ganar ½ o 1 stop · Mitad = a la entrada +2 a medio camino "
               "· Sigue = va detrás del precio"),
}


def _inside(n: dict) -> list[str]:
    """What happened inside the trades, in words."""
    out = [f"De {n['stops']:,} stops completos, {n['medio']:.0%} había ido antes al menos medio stop a favor y {n['uno']:.0%} uno entero.",
           f"En {n['luego']:.0%} de esos stops, el precio llegó al objetivo más tarde ese mismo día."]
    if n.get("mejor") is not None:
        out.append(f"Los {n['cierres']:,} que salieron por cierre llegaron a ir {_usd(n['mejor'])} en promedio y terminaron en {_usd(n['quedo'])}.")
    return out


def _money(table):
    return {b: v[0] for b, v in table.items()}


def _cut(fig, what):
    """One or more cuts of every set up on a page."""
    S, names, title, sub = what
    _head(fig, title, sub)
    y = 0.885
    for cut in names:
        rows = [s for s in S if cut in s["cuts"]]
        if cut == "hora":                    # one that trades at night would squeeze the rest
            rows = [s for s in rows if len(s["cuts"][cut]["cols"]) <= 9] or rows
        if not rows:
            continue
        if len(names) > 1:
            _section(fig, y, NOTES[cut][0], NOTES[cut][1])
            y -= 0.036
        cols = max((s["cuts"][cut]["cols"] for s in rows), key=len)
        if cut == "hora":
            cols = sorted({c for s in rows for c in s["cuts"][cut]["cols"]}, key=lambda c: int(c[:-1]))
        step = min(0.036, (0.72 if len(names) == 1 else 0.2) / len(rows))
        y = _grid(fig, y, [(s["name"], s["label"] if step > 0.03 else "", _money(s["cuts"][cut]["all"])) for s in rows],
                  cols, step=step, size=(8.5 if len(cols) <= 9 else 5) if step > 0.018 else 7) - 0.04
    fig.text(L, y + 0.016, "Son versiones parecidas: si todas coinciden, es casi el mismo dato repetido, no varias pruebas "
             "distintas.", fontsize=7.5, color=INK3)


def _cut_years(fig, what):
    """[(set up, cut)]: several set ups with one cut, or several cuts of one."""
    same = len({c for _, c in what}) == 1 and len({id(s) for s, _ in what}) > 1
    _head(fig, f"{NOTES[what[0][1]][0]}, año por año" if same else f"{what[0][0]['name']}, año por año",
          "Es de fiar lo que gana en la mayoría de los años, no solo en el total")
    y = 0.885
    for s, cut in what:
        t = s["cuts"][cut]
        if same:
            _section(fig, y, f"{s['name']} · {s['label']}" if s["label"] else s["name"])
        else:
            _section(fig, y, NOTES[cut][0], NOTES[cut][1])
            y -= 0.012
            for line in _inside(t["nota"]) if t.get("nota") else []:
                fig.text(L, y - 0.018, line, fontsize=8, color=INK2)
                y -= 0.015
        y = _grid(fig, y - 0.022, [(k, "", _money(t["years"][k])) for k in sorted(t["years"])], t["cols"],
                  x0=0.13, step=min(0.021, 0.2 / len(t["years"])), size=7.5) - 0.04


def _one(fig, s):
    m = s["meta"]
    _head(fig, s["name"], f"{m['symbol']} · {_date(pd.Timestamp(m['start']))} al {_date(pd.Timestamp(m['end']))} · "
          f"{m.get('position') or ''} · con comisiones y deslizamiento", s["label"])
    if s["old"]:
        fig.text(L, 0.906, "Prueba vieja: cerraba a las 16:00 y no a las 16:55. Repítela para un resultado correcto.",
                 fontsize=8.5, weight="bold", color=BAD)
    fig.text(L, 0.862, _usd(s["total"]), fontsize=32, weight="bold", color=_col(s["total"]))
    extra = f"{_usd(s['month'])} al mes en promedio"
    if s["contracts"] and s["contracts"][0] > 1:
        n, what = s["contracts"]
        extra += f" · con 1 {what}: {_usd(s['total'] / n)} en total y {_usd(s['dd'] / n)} de peor caída"
    fig.text(L, 0.843, extra, fontsize=9, color=INK2)
    tiles = (("Factor", _pf(s["pf"])), ("Acierto", f"{s['wr']:.0%}"), ("Por trade", _usd(s["avg"])),
             ("Trades", f"{s['n']:,}"), ("Peor caída", _usd(s["dd"])),
             ("Últ. 12 meses", "—" if s["short"] else _usd(s["last12"])),
             ("Meses en +", f"{s['months_up']:.0%}"))
    w = (R - L) / len(tiles)
    _rule(fig, 0.829)
    for i, (k, v) in enumerate(tiles):
        fig.text(L + w * i, 0.812, k, fontsize=7.5, color=INK3)
        fig.text(L + w * i, 0.793, v, fontsize=12.5, weight="bold", color=INK)
    _rule(fig, 0.782)

    _section(fig, 0.76, "Cómo creció")
    ax = _axes(fig, [0.115, 0.605, R - 0.115, 0.145])
    t0 = pd.Timestamp(m["start"])
    x, c = [t0, *s["when"]], np.r_[0.0, s["cum"]]
    ax.axhline(0, color=INK3, linewidth=0.7)
    ax.plot(x, c, color=LINE, linewidth=1.5)
    ax.set_xlim(t0, max(x[-1], t0 + pd.Timedelta(days=1)))
    ax.set_xticklabels([])
    _section(fig, 0.585, "Cuánto estuvo por debajo de su mejor momento",
             f"La peor caída fue de {_date(s['dd_from'])} a {_date(s['dd_to'])}. "
             f"Más trades seguidos sin ganar: {s['losing']}.")
    ax2 = _axes(fig, [0.115, 0.49, R - 0.115, 0.07])
    ax2.fill_between(x, np.r_[0.0, s["fall"]], 0, color=BAD, alpha=0.3, linewidth=0, step="post")
    ax2.set_xlim(ax.get_xlim())
    ax2.set_ylim(min(s["fall"].min() * 1.05, -1), 0)
    ax2.locator_params(axis="y", nbins=3)
    from matplotlib.dates import AutoDateLocator, DateFormatter
    if (x[-1] - t0).days > 800:
        from matplotlib.dates import YearLocator
        ax2.xaxis.set_major_locator(YearLocator())
        ax2.xaxis.set_major_formatter(DateFormatter("%Y"))
    else:
        loc = AutoDateLocator(maxticks=8)
        ax2.xaxis.set_major_locator(loc)
        ax2.xaxis.set_major_formatter(DateFormatter("%d/%m/%y"))
    ax2.xaxis.grid(False)

    _section(fig, 0.45, "Por año")
    yrs = s["by_year"]
    _bars(fig, [L, 0.33, 0.40, 0.105], [str(y) if len(yrs) < 9 else f"'{y % 100:02d}" for y in yrs.index], yrs)
    _section(fig, 0.45, "Por hora de entrada (Nueva York)", x=0.53)
    _bars(fig, [0.53, 0.33, 0.40, 0.105], [h[:2].lstrip("0") or "0" for h in s["hours"]], s["hours"].values())

    _section(fig, 0.295, "Mes por mes")
    bm = s["by_month"]
    years = sorted(set(bm.index.year))[-18:]
    top = float(np.percentile(bm.abs(), 95)) or 1.0
    x0, w = 0.115, (R - 0.115) / 13
    y = 0.277
    for i, name in enumerate([*MONTHS, "Año"]):
        fig.text(x0 + w * (i + 0.5), y, name, fontsize=7.5, color=INK3, ha="center")
    step = min(0.0225, 0.172 / len(years))
    size = 7.5 if step > 0.015 else 6
    y -= 0.007
    for yr in years:
        y -= step
        fig.text(L, y + step * 0.3, str(yr), fontsize=size, color=INK2)
        for i in range(12):
            p = pd.Period(year=yr, month=i + 1, freq="M")
            if p in bm.index:
                v = float(bm[p])
                _rect(fig, x0 + w * i + 0.001, y + 0.0008, w - 0.002, step - 0.0016, _tint(v, top))
                fig.text(x0 + w * (i + 0.5), y + step * 0.3, _k(v), fontsize=size, color=INK, ha="center")
        v = float(yrs[yr])
        fig.text(x0 + w * 12.5, y + step * 0.3, _k(v), fontsize=size, weight="bold", color=_col(v), ha="center")
    total = sum(s["exits"].values()) or 1
    parts: dict[str, int] = {}
    for k, n in s["exits"].items():
        parts[EXITS.get(k, k)] = parts.get(EXITS.get(k, k), 0) + n
    fig.text(L, 0.062, "Cómo cerraron:  " + "  ·  ".join(
        f"{k} {n / total:.0%}" for k, n in sorted(parts.items(), key=lambda kv: -kv[1])), fontsize=8.5, color=INK2)


def build_backtest_pdf(runs: list[dict], now=None) -> bytes:
    """`runs`: full saved runs (BacktestManager.get). One alone gives its page;
    several give the comparison first, from the one that made most to least."""
    import matplotlib
    from matplotlib import font_manager
    from matplotlib.backends.backend_pdf import PdfPages
    S = sorted((numbers(r) for r in runs if r.get("equity")), key=lambda s: -s["total"])
    if not S:
        raise ValueError("Esa prueba no tiene trades.")
    for f in FONTS.glob("*.ttf"):
        font_manager.fontManager.addfont(str(f))
    made = f"generado el {_ny(now or datetime.now().astimezone()):%d-%m-%Y %H:%M} ET"
    many = len(S) > 1
    cover = next((r["mejorar"] for r in runs if r.get("mejorar")), None)
    pages = ([(_improve, cover)] if cover else []) + ([(_by_hand, cover)] if cover and cover.get("hand") else []) + ([(_compare, S), (_years, S)] if many else [])
    if many:
        pages.append((_cut, (S, ("hora",), *NOTES["hora"])))
        if any("dia" in s["cuts"] for s in S):
            pages.append((_cut, (S, ("movimiento", "dia", "lado"), "Cuándo ganan", "Ganancia de cada set up, en dólares")))
        if any("objetivo" in s["cuts"] for s in S):
            pages.append((_cut, (S, ("objetivo",), *NOTES["objetivo"])))
        for cut in ("salida", "stop", "manejo"):
            if any(cut in s["cuts"] for s in S):
                pages.append((_cut, (S, (cut,), *NOTES[cut])))
    dated = lambda cut: [(s, cut) for s in S if (s["cuts"].get(cut) or {}).get("years")]      # noqa: E731
    groups = [dated(c) for c in ("hora", "movimiento", "objetivo")] if many else \
        [[x for c in ("salida", "stop", "manejo", "objetivo", "hora", "movimiento", "dia", "lado") for x in dated(c)]]
    later = []
    for g in groups:
        each = 3 if max([len(s["cuts"][c]["years"]) for s, c in g] or [0]) <= 9 else 2
        later += [(_cut_years, g[i:i + each]) for i in range(0, len(g), each)]
    if many:
        pages += later
    pages += [(_one, s) for s in S]
    if not many:
        pages += later                               # one alone: its summary first
    buf = io.BytesIO()
    # "$" is money, not math; 42 embeds the letters so any phone shows them
    with matplotlib.rc_context({"text.parse_math": False, "pdf.fonttype": 42,
                                "font.family": ["Geist PDF", "DejaVu Sans"]}), \
            PdfPages(buf, metadata={"Title": "Backtest de los set ups", "Author": "GHOST"}) as pdf:
        Page = _page_class()
        for i, (draw, what) in enumerate(pages, 1):
            fig = Page(figsize=(8.27, 11.69))          # A4
            draw(fig, what)
            _foot(fig, i, made)
            pdf.savefig(fig)
    return buf.getvalue()


def main() -> int:
    """python -m signal_engine.output.backtest_pdf <folder> <out.pdf> <run id>...
    The dashboard builds the PDF this way, in a process of its own: 12 set ups
    over 16 years take a while, and the live bot must not wait for it."""
    import json
    import sys
    folder, out, ids = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:]
    runs = []
    for i in ids:
        run, csv = json.loads((folder / f"{i}.json").read_text()), folder / f"{i}.shadow.csv"
        runs.append({**run, "cuts": cuts(run, csv if csv.exists() else None)})
    tmp = out.with_suffix(".part")
    tmp.write_bytes(build_backtest_pdf(runs))
    tmp.replace(out)                                 # whole or not there at all
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
