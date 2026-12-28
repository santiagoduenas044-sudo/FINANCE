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
        self.jobs: list[dict] = []           # the runs of the last start, with their process
        self._what: dict = {}
        # "Todos los set ups": the ones still to run
        self.queue: list[int] = []
        self.queue_total = 0
        self._lock = threading.RLock()
        self.on_done = None                  # called when "Todos los set ups" ends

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
            if sp.setup and not sp.retired and sp.kind == "zonas":      # TENDENCIA: "Las 9 nuevas"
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
        """One run, or with setup="todos" every running set up, a few at a
        time (`slots`); each is a separate low-priority process, so the live
        bot always gets the processor first."""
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
        labels = {x["setup"]: x["label"] for x in self.setups()}
        queue: list[int] = []
        if setup == "todos":
            queue = list(labels)
        elif setup is not None:
            if setup not in labels:
                raise BacktestError(f"No existe el Set up {setup} (o está retirado).")
            strategy = labels[setup]
        elif strategy not in self.strategies():
            raise BacktestError(f"Estrategia desconocida: {strategy}")
        if not (self.root / "market_data" / symbol / f"{data}_1m.csv").exists():
            raise BacktestError(f"No hay datos {data} de {symbol}; descárgalos primero.")

        self.jobs, self.queue, self.queue_total = [], queue, len(queue)
        self._what = dict(symbol=symbol, data=data, start=start, end=end)
        if queue:
            self._advance()
            threading.Thread(target=self._watch, daemon=True).start()
        else:
            self._launch(strategy=strategy, setup=setup)
        return self.status()

    @staticmethod
    def slots() -> int:
        """How many run at once: half the processor cores, 3 at most, and one
        only on a small machine (each run holds years of minutes in memory)."""
        try:
            gb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") / 1e9
        except (ValueError, OSError, AttributeError):
            gb = 8.0
        return max(1, min(3, (os.cpu_count() or 2) // 2, int(gb // 5)))

    def _launch(self, *, strategy, setup) -> None:
        w = self._what
        run_id = time.strftime("%Y%m%d-%H%M%S") + (f"-s{setup}" if setup is not None else "")
        self.dir.mkdir(parents=True, exist_ok=True)
        out, prog, logf = (self.dir / f"{run_id}.json", self.dir / f"{run_id}.progress.json",
                           self.dir / f"{run_id}.log")
        cmd = [self.python, "scripts/audit_real_data.py", "--offline",
               "--csv-root", str(self.root / "market_data"), "--symbol", w["symbol"],
               "--contract", w["data"], "--start", w["start"], "--end", w["end"],
               "--json-out", str(out), "--progress-file", str(prog)]
        cmd += ["--setup", str(setup)] if setup is not None else ["--strategy", strategy]
        env = {**os.environ, "PYTHONPATH": str(self.root)}
        with open(logf, "w") as log:
            proc = subprocess.Popen(
                cmd, cwd=self.root, env=env, stdout=log, stderr=subprocess.STDOUT,
                # lower priority: the live bot's cycle always wins the CPU
                preexec_fn=(lambda: os.nice(10)) if hasattr(os, "nice") else None)
        self.jobs.append({"proc": proc, "id": run_id, **w, "strategy": strategy,
                          "setup": setup, "started": time.time()})

    def _alive(self) -> list[dict]:
        return [j for j in self.jobs if j["proc"].poll() is None]

    def _advance(self) -> None:
        """Start the next set ups of the queue while there is a free slot."""
        with self._lock:
            labels = {x["setup"]: x["label"] for x in self.setups()} if self.queue else {}
            while self.queue and len(self._alive()) < self.slots():
                nxt = self.queue.pop(0)
                if nxt in labels:
                    self._launch(strategy=labels[nxt], setup=nxt)

    def _watch(self, every: float = 1.0) -> None:
        while self.queue or self._alive():
            self._advance()
            time.sleep(every)
        if self.on_done is not None:
            try:
                self.on_done()                   # e.g. the PDF of what just ended
            except Exception:  # noqa: BLE001 - never worth a failed backtest
                pass

    def running(self) -> bool:
        return bool(self._alive())

    def cancel(self) -> dict:
        with self._lock:
            self.queue, self.queue_total = [], 0
            alive = self._alive()
        for j in alive:
            j["proc"].terminate()
        for j in alive:
            try:
                j["proc"].wait(timeout=10)
            except subprocess.TimeoutExpired:
                j["proc"].kill()
        return self.status()

    def _state(self, job: dict) -> dict:
        cur = {k: v for k, v in job.items() if k != "proc"}
        try:
            cur["progress"] = json.loads((self.dir / f"{cur['id']}.progress.json").read_text())
        except (OSError, ValueError):
            cur["progress"] = None
        cur["elapsed"] = round(time.time() - cur["started"])
        if job["proc"].poll() is None:
            cur["state"] = "running"
        elif (self.dir / f"{cur['id']}.json").exists():
            cur["state"] = "done"
        else:
            cur["state"] = "failed"
            cur["log_tail"] = _tail(self.dir / f"{cur['id']}.log", 15)
        return cur

    def status(self) -> dict:
        """The run going on (the oldest one of a queue), or how the last ended.
        A queue adds `queue_total`, `queue_done`, `active` (labels) and
        `queue_failed` (the set ups whose run ended without a result)."""
        self._advance()
        if not self.jobs:
            return {"state": "idle"}
        alive = self._alive()
        cur = self._state(alive[0] if alive else self.jobs[-1])
        if self.queue_total:
            ended = [self._state(j) for j in self.jobs if j not in alive]
            cur.update(queue_total=self.queue_total, queue_left=list(self.queue),
                       queue_done=len(ended), active=[j["strategy"] for j in alive],
                       queue_failed=[e["strategy"] for e in ended if e["state"] == "failed"])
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
