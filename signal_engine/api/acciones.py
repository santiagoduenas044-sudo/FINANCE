"""FVG 15 on stocks (scripts/acciones.py) launched from Backtest > Acciones.
A paper test that only reads prices: never an order."""
from __future__ import annotations

import os
import subprocess
import time

from .portafolio import _TICKERS, PortfolioError, PortfolioManager


class StocksManager(PortfolioManager):
    def __init__(self, root, python: str | None = None):
        super().__init__(root, python)
        self.dir = self.root / "data_store" / "acciones"

    def start(self, *, capital: float = 1000.0, apalancamiento: float = 2.0,  # type: ignore[override]
              cortos: bool = True, acciones: str = "") -> dict:
        if self.running():
            raise PortfolioError("La prueba de acciones ya está corriendo; espera a que termine.")
        if not 50 <= capital <= 1_000_000:
            raise PortfolioError("El capital debe estar entre $50 y $1,000,000.")
        if apalancamiento not in (1, 2, 4):
            raise PortfolioError("El apalancamiento puede ser 1, 2 o 4 veces.")
        acciones = acciones.replace(" ", "").upper().strip(",")
        if acciones and not _TICKERS.match(acciones):
            raise PortfolioError("Escribe hasta 16 símbolos separados por coma (NVDA,TSLA).")
        self.dir.mkdir(parents=True, exist_ok=True)
        run_id = time.strftime("%Y%m%d-%H%M%S")
        cmd = [self.python, "scripts/acciones.py", "--capital", f"{capital:.0f}",
               "--apalancamiento", f"{apalancamiento:g}", "--json-out", str(self.dir / f"{run_id}.json")]
        if not cortos:
            cmd.append("--solo-long")
        if acciones:
            cmd += ["--acciones", acciones]
        with open(self.dir / f"{run_id}.txt", "w") as fh:
            self.proc = subprocess.Popen(
                cmd, cwd=self.root, env={**os.environ, "PYTHONPATH": str(self.root)}, stdout=fh,
                stderr=subprocess.STDOUT, preexec_fn=(lambda: os.nice(10)) if hasattr(os, "nice") else None)
        self.current = {"id": run_id, "started": time.time()}
        return self.status()
