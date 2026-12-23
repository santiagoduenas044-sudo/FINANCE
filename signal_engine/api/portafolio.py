"""COSECHA (the monthly portfolio) launched from the dashboard (Cosecha page).

Runs scripts/portafolio.py as a separate low-priority process and keeps its
printed report in data_store/portafolio/<time>.txt, so the phone can start it
and read the result without a Terminal. It only reads prices: never an order.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

_TICKERS = re.compile(r"^[A-Z0-9.\-]{1,10}(,[A-Z0-9.\-]{1,10}){0,15}$")


class PortfolioError(ValueError):
    """A request the dashboard should show back to the operator."""


class PortfolioManager:
    def __init__(self, root: Path, python: str | None = None):
        self.root = Path(root)
        self.dir = self.root / "data_store" / "portafolio"
        self.data = self.root / "market_data" / "daily"
        self.python = python or sys.executable
        self.proc: subprocess.Popen | None = None
        self.current: dict | None = None

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def fresh_data(self) -> bool:
        """Prices already downloaded today (then the run reuses them)."""
        f = self.data / "QQQ.csv"
        return f.exists() and time.time() - f.stat().st_mtime < 12 * 3600

    def start(self, *, aporte: float = 125.0, cortos: bool = False, comparar: str = "",
              desde: str = "2015-01-01") -> dict:
        if self.running():
            raise PortfolioError("El portafolio ya se está probando; espera a que termine.")
        if not (10 <= aporte <= 100_000):
            raise PortfolioError("El aporte debe estar entre $10 y $100,000 al mes.")
        comparar = comparar.replace(" ", "").upper()
        if comparar and not _TICKERS.match(comparar):
            raise PortfolioError("Para comparar, escribe símbolos separados por coma (SMH,ARKK).")
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", desde or ""):
            raise PortfolioError("Fecha no válida (AAAA-MM-DD).")
        self.dir.mkdir(parents=True, exist_ok=True)
        run_id = time.strftime("%Y%m%d-%H%M%S")
        cmd = [self.python, "scripts/portafolio.py", "--aporte", f"{aporte:g}", "--desde", desde]
        cmd += ["--json-out", str(self.dir / f"{run_id}.json")]
        if cortos:
            cmd.append("--cortos")
        if comparar:
            cmd += ["--comparar", comparar]
        if self.fresh_data():
            cmd.append("--offline")
        env = {**os.environ, "PYTHONPATH": str(self.root)}
        with open(self.dir / f"{run_id}.txt", "w") as fh:
            self.proc = subprocess.Popen(
                cmd, cwd=self.root, env=env, stdout=fh, stderr=subprocess.STDOUT,
                preexec_fn=(lambda: os.nice(10)) if hasattr(os, "nice") else None)
        self.current = {"id": run_id, "aporte": aporte, "cortos": cortos, "comparar": comparar,
                        "desde": desde, "started": time.time()}
        return self.status()

    def result(self) -> dict | None:
        """The newest finished run, as data (curves, kinds, years, names)."""
        for f in sorted(self.dir.glob("*.json"), reverse=True) if self.dir.exists() else []:
            try:
                return {"id": f.stem, **json.loads(f.read_text())}
            except (OSError, ValueError):
                continue
        return None

    def status(self) -> dict:
        cur = self.current
        if cur is None:                                   # after a restart: the last report
            files = sorted(self.dir.glob("*.txt")) if self.dir.exists() else []
            if not files:
                return {"state": "idle"}
            cur = {"id": files[-1].stem}
        try:
            text = (self.dir / f"{cur['id']}.txt").read_text(errors="ignore")[-30000:]
        except OSError:
            text = ""
        # the download lines ("bajando NVDA...") only while it runs
        if not (self.running() and self.current is cur):
            text = "\n".join(l for l in text.splitlines() if not l.startswith("  bajando "))
        state = "running" if self.running() and self.current is cur else "done"
        if state == "done" and self.proc is not None and self.current is cur \
                and self.proc.returncode not in (0, None):
            state = "failed"
        return {**cur, "state": state, "text": text,
                "elapsed": round(time.time() - cur["started"]) if "started" in cur else None}
