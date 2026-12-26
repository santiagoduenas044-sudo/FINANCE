"""Backtest PDFs made in the background and kept until a run changes."""
from __future__ import annotations

import hashlib
import os
import subprocess
import threading
from pathlib import Path

KEEP = 8


class PdfMaker:
    def __init__(self, manager):
        self.runs = manager
        self.dir = Path(manager.dir) / "pdf"
        self._procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    def path(self, ids: list[str]) -> Path:
        """The same runs give the same file; a new run or new code, another."""
        from ..output import backtest_pdf, cuando
        h = hashlib.sha256()
        for f in [Path(backtest_pdf.__file__), Path(cuando.__file__),
                  *(self.runs.dir / f"{i}{x}" for i in ids for x in (".json", ".shadow.csv"))]:
            h.update(f"{f.name}:{f.stat().st_mtime_ns if f.exists() else 0}|".encode())
        return self.dir / f"{h.hexdigest()[:24]}.pdf"

    def ask(self, ids: list[str]) -> dict:
        """{"state": "ready" | "working" | "failed", "error"}; starts it if needed."""
        out = self.path(ids)
        with self._lock:
            if out.exists():
                self._procs.pop(out.stem, None)
                return {"state": "ready"}
            p, logf = self._procs.get(out.stem), out.with_suffix(".log")
            if p is not None:
                code = p.poll()
                if code is None:
                    return {"state": "working"}
                if out.exists():
                    return {"state": "ready"}
                del self._procs[out.stem]                 # asking again tries again
                lines = logf.read_text(errors="ignore").strip().splitlines() if logf.exists() else []
                return {"state": "failed", "error": (lines[-1] if lines else f"código {code}")[:200]}
            self.dir.mkdir(parents=True, exist_ok=True)
            for old in sorted(self.dir.glob("*.pdf"), key=lambda f: f.stat().st_mtime)[:-KEEP]:
                old.unlink(missing_ok=True)
                old.with_suffix(".log").unlink(missing_ok=True)
            root = Path(__file__).resolve().parents[2]
            with open(logf, "w") as log:
                self._procs[out.stem] = subprocess.Popen(
                    [self.runs.python, "-m", "signal_engine.output.backtest_pdf", str(self.runs.dir), str(out), *ids],
                    cwd=root, env={**os.environ, "PYTHONPATH": str(root)}, stdout=log, stderr=subprocess.STDOUT,
                    preexec_fn=(lambda: os.nice(5)) if hasattr(os, "nice") else None)
            return {"state": "working"}
