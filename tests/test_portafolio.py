"""COSECHA (scripts/portafolio.py): monthly contributions, base + swing opportunities."""
import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("portafolio", ROOT / "scripts" / "portafolio.py")
pf = importlib.util.module_from_spec(spec)
sys.modules["portafolio"] = pf          # dataclasses look their module up
spec.loader.exec_module(pf)


def _bars(seed, drift=0.0006, n=1500):
    rng = np.random.default_rng(seed)
    days = pd.bdate_range("2018-01-01", periods=n)
    close = 100 * np.exp(np.cumsum(rng.normal(drift, 0.015, n)))
    open_ = close * np.exp(rng.normal(0, 0.004, n))
    high = np.maximum(open_, close) * (1 + np.abs(rng.normal(0, 0.006, n)))
    low = np.minimum(open_, close) * (1 - np.abs(rng.normal(0, 0.006, n)))
    return pd.DataFrame({"open": open_, "high": high, "low": low, "close": close}, index=days)


def _data():
    return {t: _bars(i) for i, t in enumerate(pf.ETFS + pf.STOCKS)}


def test_every_dollar_is_accounted_for():
    data = _data()
    r = pf.simulate(data, "2019-01-01", None, 125.0, 0.68, "QQQ")
    months = len({(d.year, d.month) for d, *_ in r.days})
    assert r.days[-1][2] == 125.0 * months                  # contributed
    assert r.trades, "no opportunity in 5 years of a rising market"
    for t in r.trades:
        assert t.usd >= 20 - 1e-9 and t.stop < t.entry < t.target
        assert 0.03 - 1e-9 <= (t.entry - t.stop) / t.entry <= pf.KINDS[t.kind][1] + 1e-9
        assert t.exit_day >= t.entry_day
    assert len({t.ticker for t in r.trades if t.why == "abierta"}) <= 3


def test_buy_every_month_benchmark_has_no_trades():
    data = _data()
    r = pf.simulate(data, "2019-01-01", None, 125.0, 0.68, "QQQ", opportunities=False)
    assert not r.trades
    qqq = data["QQQ"].loc["2019-01-01":]
    first = [d for i, d in enumerate(qqq.index) if i == 0 or d.month != qqq.index[i - 1].month]
    shares = sum(125.0 / (qqq.at[d, "close"] * (1 + pf.SLIP)) for d in first)
    assert abs(r.days[-1][1] - shares * qqq["close"].iloc[-1]) < 1e-6


def test_report_reads_well():
    data = _data()
    runs = pf.run_all(data, "2019-01-01", None, 125.0, 0.68, "QQQ")
    text = pf.report(runs, "TODO") + "\n" + pf.trades_report(runs[0])
    assert "solo QQQ cada mes" in text and "oportunidades:" in text and "por año" in text
    s = pf.stats(runs[1])
    assert -1 < s["dd"] <= 0 and s["contributed"] > 0


def test_compared_etfs_are_bought_each_month_and_never_traded():
    data = _data()
    late = _bars(99).loc["2021-03-01":]                  # an ETF that started later
    runs = pf.run_all(data, "2019-01-01", None, 125.0, 0.68, "QQQ", {"NANC": late})
    assert runs[-1].name == "solo NANC cada mes (desde 2021-03)" and not runs[-1].trades
    assert all(t.ticker != "NANC" for t in runs[0].trades)


def test_the_watch_list_takes_any_company(tmp_path):
    f = tmp_path / "lista.txt"
    f.write_text("# autos\nF GM  # Ford y GM\n\nsedg\n")
    assert pf.watchlist(f) == ["F", "GM", "SEDG"]
    assert {"F", "SEDG", "ENPH", "PLTR"} <= set(pf.watchlist())


def test_a_missing_ticker_is_skipped_not_fatal(tmp_path, monkeypatch):
    monkeypatch.setattr(pf, "DATA_DIR", tmp_path)
    _bars(1).rename_axis("date").to_csv(tmp_path / "QQQ.csv")
    out = pf.load(["QQQ", "GONE"], offline=True, required=("QQQ",))
    assert list(out) == ["QQQ"]


def test_shorts_are_the_mirror_and_only_when_asked():
    data = {t: _bars(i, drift=-0.0006) for i, t in enumerate(pf.ETFS + pf.STOCKS)}
    data["QQQ"] = _bars(0)                                # the base keeps rising
    plain = pf.simulate(data, "2019-01-01", None, 125.0, 0.68, "QQQ")
    assert all(t.side == 1 for t in plain.trades)
    r = pf.simulate(data, "2019-01-01", None, 125.0, 0.68, "QQQ", shorts=True)
    shorts = [t for t in r.trades if t.side == -1]
    assert shorts, "a falling market gave no short"
    for t in shorts:
        assert t.target < t.entry < t.stop
        assert abs(t.pnl - t.shares * (t.entry - t.exit)) < 1e-9   # gains when it falls
    assert "corto:" in pf.trades_report(r)


def test_big_drops_are_their_own_kind_and_the_card_fee_is_charged():
    data = _data()
    q = data["QQQ"].copy()
    i = q.index.get_loc(q.loc["2020-03-02":].index[0])
    q.iloc[i:i + 15, :] *= 0.85                              # a crash, then it recovers
    data["QQQ"] = q
    n = data["NVDA"].copy()
    j = n.index.get_loc(n.loc["2021-06-01":].index[0])
    n.iloc[j:, :] *= 0.9                                     # a 10 % one-day fall
    data["NVDA"] = n
    r = pf.simulate(data, "2019-01-01", None, 125.0, 0.0, "QQQ", fee=0.0385)
    kinds = {t.kind for t in r.trades}
    assert "retroceso" in kinds and kinds <= set(pf.KINDS)
    for t in r.trades:
        hold = pf.KINDS[t.kind][2]
        assert (t.entry - t.stop) / t.entry <= pf.KINDS[t.kind][1] + 1e-9
        assert len(data[t.ticker].loc[t.entry_day:t.exit_day]) <= hold + 2
    bench = pf.simulate(data, "2019-01-01", None, 125.0, 0.0, "QQQ",
                        opportunities=False, fee=0.0385)
    nofee = pf.simulate(data, "2019-01-01", None, 125.0, 0.0, "QQQ", opportunities=False)
    assert abs(bench.days[-1][1] / nofee.days[-1][1] - (1 - 0.0385)) < 1e-9
    assert "retroceso:" in pf.trades_report(r)


def test_the_whole_script_survives_missing_and_young_tickers(tmp_path, monkeypatch, capsys):
    names = list(dict.fromkeys(pf.ETFS + pf.STOCKS)) + pf.watchlist()[:20]
    for i, t in enumerate(names):
        df = _bars(i, n=2200)
        (df.iloc[1500:] if i % 7 == 6 and t not in pf.ETFS else df).rename_axis("date").to_csv(tmp_path / f"{t}.csv")
    (tmp_path / f"{names[-1]}.csv").unlink()                       # one of the list is gone
    monkeypatch.setattr(pf, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["portafolio.py", "--offline", "--cortos", "--desde", "2019-01-01",
                                      "--comparar", "SMH,KRUZ"])   # KRUZ: no such file
    assert pf.main() == 0
    out = capsys.readouterr()
    assert "SEGUNDA MITAD" in out.out and "solo SMH cada mes" in out.out
    assert "KRUZ" in out.err and "solo KRUZ" not in out.out


def test_yearly_return_agrees_with_the_profit():
    days = pd.bdate_range("2020-01-01", "2024-12-31")
    flows = pd.Series(0.0, index=days)
    flows.iloc[::21] = 100.0
    growth = np.array([1.10 ** ((days[-1] - d).days / 365.25) for d in days])
    assert abs(pf.yearly_return(flows, float((flows * growth).sum())) - 0.10) < 1e-6
    for r in pf.run_all(_data(), "2019-01-01", None, 125.0, 0.0, "QQQ", fee=0.0385):
        s = pf.stats(r)
        assert (s["cagr"] > 0) == (s["profit"] > 0), r.name       # never a gain shown as a loss


def test_the_same_list_without_rules_buys_equal_parts():
    data = _data()
    r = pf.buy_the_list(data, ["NVDA", "MSFT"], "2019-01-01", None, 100.0, 0.0)
    q = {t: pf.simulate({**data, "QQQ": data[t]}, "2019-01-01", None, 50.0, 1.0, "QQQ",
                        opportunities=False).days[-1][1] for t in ("NVDA", "MSFT")}
    assert abs(r.days[-1][1] - sum(q.values())) < 1e-6
    assert r.days[-1][2] == 100.0 * len({(d.year, d.month) for d, *_ in r.days})
