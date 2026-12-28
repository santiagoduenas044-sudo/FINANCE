"""scripts/mejorar.py launched from Backtest > Mejorar. Never an order."""
from __future__ import annotations

import os
import subprocess
import time

from .portafolio import PortfolioError, PortfolioManager


class ImproveManager(PortfolioManager):
    def __init__(self, root, python: str | None = None):
        super().__init__(root, python)
        self.dir = self.root / "data_store" / "mejorar"

    def start(self) -> dict:  # type: ignore[override]
        if self.running():
            raise PortfolioError("Ya está corriendo; espera a que termine.")
        if not (self.root / "market_data" / "NQ" / "DATABENTO_1m.csv").exists():
            raise PortfolioError("No hay datos de Databento del NQ en esta computadora.")
        self.dir.mkdir(parents=True, exist_ok=True)
        run_id = time.strftime("%Y%m%d-%H%M%S")
        with open(self.dir / f"{run_id}.txt", "w") as fh:
            self.proc = subprocess.Popen(
                [self.python, "scripts/mejorar.py", "--json-out", str(self.dir / f"{run_id}.json")],
                cwd=self.root, env={**os.environ, "PYTHONPATH": str(self.root)}, stdout=fh, stderr=subprocess.STDOUT,
                preexec_fn=(lambda: os.nice(10)) if hasattr(os, "nice") else None)
        self.current = {"id": run_id, "started": time.time()}
        return self.status()
