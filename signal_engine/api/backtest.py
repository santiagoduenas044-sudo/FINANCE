"""Backtests launched from the dashboard.

Runs scripts/audit_real_data.py — the same replay the operator runs in the
Terminal, through the real bot pipeline — as a separate low-priority process,
so a long run never slows the live bot's cycle. One run at a time. Results are
JSON files in data_store/backtests/, listed and read back by the dashboard.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from ..config.schema import STRATEGIES_DIR

_ID = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SYMBOLS = ("NQ", "ES")

# What each strategy does, in the operator's words, for the backtest screen.
STRATEGY_INFO = {
    "zones": ("Zonas de 15 min — la que usa GHOST en vivo",
              "Marca huecos de precio (FVG) frescos en velas de 15 min. Avisa 🟡 cuando el "
              "precio se acerca y solo entra en el PRIMER regreso a la zona si una vela de "
              "15 min reacciona ahí (cierra pasando la mitad de la zona). Stop de 20–35 pts "
              "desde la entrada, detrás del origen del movimiento; un solo objetivo a 3× el "
              "stop con toda la posición. Solo de día: entradas de 9:30 a 15:30 ET y todo "
              "cerrado a las 16:55. Una operación a la vez, sin límites diarios."),
    "legacy": ("Setups antiguos (5 min) — la estrategia anterior del bot",
               "Tres setups en velas de 5 min: ruptura del rango de apertura (ORB), barrida "
               "de liquidez (toma los stops de un máximo/mínimo y rechaza) y recuperación "
               "del VWAP. Un filtro de confluencia (tendencia, estructura, VWAP, volumen) "
               "decide si opera. Objetivos 1R y 2R."),
}


class BacktestError(ValueError):
    """A request the dashboard should show back to the operator."""


class BacktestManager:
    def __init__(self, root: Path, python: str | None = None):
        self.root = Path(root)
        self.dir = self.root / "data_store" / "backtests"
        self.python = python or sys.executable
        self.proc: subprocess.Popen | None = None
        self.current: dict | None = None
        # "Todos los set ups": the ones still to run, one after the other
        self.queue: list[int] = []
        self.queue_total = 0
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ #
    def strategies(self) -> list[str]:
        return sorted(p.stem for p in STRATEGIES_DIR.glob("*.yaml")) + ["legacy"]

    def setups(self) -> list[dict]:
        """The GHOST set ups that still run (Set up 1 and the shadows not
        retired), so a past period can be replayed with each one's rules."""
        from ..runtime.shadows import load_specs
        from ..versions import main_setup_label
        out = [{"setup": 1, "label": main_setup_label("GHOST"),
                "about": "La estrategia de GHOST tal cual."}]
        for sp in sorted(load_specs("ghost"), key=lambda x: x.setup or 0):
            if sp.setup and not sp.retired:
                out.append({"setup": sp.setup, "label": sp.label, "about": sp.about})
        return out

    def datasets(self) -> list[dict]:
        """1-minute CSVs under market_data/<SYMBOL>/<SOURCE>_1m.csv with their
        date range (first and last line only — the file can be 100 MB)."""
        out = []
        for sym in _SYMBOLS:
            for f in sorted((self.root / "market_data" / sym).glob("*_1m.csv")):
                first, last = _first_last_dates(f)
                if first and last:
                    out.append({"symbol": sym, "data": f.name[:-len("_1m.csv")],
                                "first": first, "last": last,
                                "size_mb": round(f.stat().st_size / 1e6, 1)})
        return out

    # ------------------------------------------------------------------ #
    def start(self, *, symbol: str, data: str, start: str, end: str,
              strategy: str, setup: int | str | None = None) -> dict:
        """One run, or with setup="todos" every running set up one after the
        other (never at the same time: the live bot keeps the CPU)."""
        with self._lock:
            return self._start(symbol=symbol, data=data, start=start, end=end,
                               strategy=strategy, setup=setup)

    def _start(self, *, symbol, data, start, end, strategy, setup) -> dict:
        if self.running() or self.queue:
            raise BacktestError("Ya hay un backtest corriendo; espera o cancélalo.")
        if symbol not in _SYMBOLS:
            raise BacktestError(f"Símbolo no válido: {symbol}")
        if not _ID.match(data or ""):
            raise BacktestError("Fuente de datos no válida.")
        if not (_DATE.match(start or "") and _DATE.match(end or "")) or start > end:
            raise BacktestError("Fechas no válidas (AAAA-MM-DD, desde ≤ hasta).")
        queue: list[int] = []
        if setup == "todos":
            queue = [x["setup"] for x in self.setups()]
            setup = queue.pop(0)
        if setup is not None:
            label = next((x["label"] for x in self.setups() if x["setup"] == setup), None)
            if label is None:
                raise BacktestError(f"No existe el Set up {setup} (o está retirado).")
            strategy = label
        elif strategy not in self.strategies():
            raise BacktestError(f"Estrategia desconocida: {strategy}")
        if not (self.root / "market_data" / symbol / f"{data}_1m.csv").exists():
            raise BacktestError(f"No hay datos {data} de {symbol}; descárgalos primero.")

        self.queue, self.queue_total = queue, (len(queue) + 1 if queue else 0)
        self._launch(symbol=symbol, data=data, start=start, end=end, strategy=strategy,
                     setup=setup)
        if self.queue:
            threading.Thread(target=self._watch, daemon=True).start()
        return self.status()

    def _launch(self, *, symbol, data, start, end, strategy, setup) -> None:
        run_id = time.strftime("%Y%m%d-%H%M%S") + (f"-s{setup}" if setup is not None else "")
        self.dir.mkdir(parents=True, exist_ok=True)
        out, prog, logf = (self.dir / f"{run_id}.json", self.dir / f"{run_id}.progress.json",
                           self.dir / f"{run_id}.log")
        cmd = [self.python, "scripts/audit_real_data.py", "--offline",
               "--csv-root", str(self.root / "market_data"), "--symbol", symbol,
               "--contract", data, "--start", start, "--end", end,
               "--json-out", str(out), "--progress-file", str(prog)]
        cmd += ["--setup", str(setup)] if setup is not None else ["--strategy", strategy]
        env = {**os.environ, "PYTHONPATH": str(self.root)}
        with open(logf, "w") as log:
            self.proc = subprocess.Popen(
                cmd, cwd=self.root, env=env, stdout=log, stderr=subprocess.STDOUT,
                # lower priority: the live bot's cycle always wins the CPU
                preexec_fn=(lambda: os.nice(10)) if hasattr(os, "nice") else None)
        self.current = {"id": run_id, "symbol": symbol, "data": data, "start": start,
                        "end": end, "strategy": strategy, "setup": setup,
                        "started": time.time()}

    def _advance(self) -> None:
        """Start the next set up of the queue once the current one ended."""
        with self._lock:
            if not self.queue or self.running() or self.current is None:
                return
            nxt = self.queue.pop(0)
            label = next((x["label"] for x in self.setups() if x["setup"] == nxt), None)
            if label is None:
                return self._advance()
            c = self.current
            self._launch(symbol=c["symbol"], data=c["data"], start=c["start"], end=c["end"],
                         strategy=label, setup=nxt)

    def _watch(self, every: float = 5.0) -> None:
        while self.queue:
            proc = self.proc
            if proc is not None:
                proc.wait()
            self._advance()
            time.sleep(every if self.queue else 0)

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def cancel(self) -> dict:
        with self._lock:
            self.queue, self.queue_total = [], 0
        if self.running():
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        return self.status()

    def status(self) -> dict:
        self._advance()
        if self.current is None:
            return {"state": "idle"}
        cur = dict(self.current)
        if self.queue_total:
            cur["queue_total"] = self.queue_total
            cur["queue_done"] = self.queue_total - len(self.queue) - (1 if self.running() else 0)
            cur["queue_left"] = list(self.queue)
        prog = self.dir / f"{cur['id']}.progress.json"
        try:
            cur["progress"] = json.loads(prog.read_text())
        except (OSError, ValueError):
            cur["progress"] = None
        cur["elapsed"] = round(time.time() - cur["started"])
        if self.running():
            cur["state"] = "running"
        elif (self.dir / f"{cur['id']}.json").exists():
            cur["state"] = "done"
        else:
            cur["state"] = "failed"
            cur["log_tail"] = _tail(self.dir / f"{cur['id']}.log", 15)
        return cur

    # ------------------------------------------------------------------ #
    def runs(self) -> list[dict]:
        out = []
        for f in sorted(self.dir.glob("*.json"), reverse=True) if self.dir.exists() else []:
            if f.name.endswith(".progress.json"):
                continue
            try:
                d = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            out.append({"id": f.stem, "meta": d.get("meta"), "total": d.get("total")})
        return out

    def get(self, run_id: str) -> dict:
        if not _ID.match(run_id or ""):
            raise BacktestError("id no válido")
        f = self.dir / f"{run_id}.json"
        if not f.exists():
            raise BacktestError("no existe ese backtest")
        return json.loads(f.read_text())


def _first_last_dates(path: Path) -> tuple[str | None, str | None]:
    try:
        with open(path, "rb") as fh:
            fh.readline()                               # header
            first = fh.readline().decode(errors="ignore")
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 4096))
            last = fh.read().decode(errors="ignore").strip().splitlines()[-1]
        return first[:10] or None, last[:10] or None
    except (OSError, IndexError):
        return None, None


def _tail(path: Path, n: int) -> list[str]:
    try:
        return path.read_text(errors="ignore").splitlines()[-n:]
    except OSError:
        return []
