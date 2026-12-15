"""Send the record by e-mail now, from the Mac (the same as !mail on Discord).

    bash deploy/macos/ctl.sh correo probar

Reads MAIL_* from .env (written by `ctl.sh correo`); never prints the password.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.removeprefix("export ").split("=", 1)
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if key.startswith("MAIL_") or key.startswith("BOT_FONDEO"):
            os.environ.setdefault(key, val)


def main() -> None:
    _load_env(ROOT / ".env")
    from signal_engine.config.schema import EngineConfig
    from signal_engine.output.mailer import send_report
    from signal_engine.paper.tracker import PaperTradeTracker
    from signal_engine.runtime.bootstrap import DEFAULT_PAPER_DIR

    cfg = EngineConfig.load_active()
    rt = SimpleNamespace(paper_tracker=PaperTradeTracker(store_dir=DEFAULT_PAPER_DIR),
                         live_feeds={"NQ": None}, shadows=None,
                         _point_values=lambda sym: {f"{cfg.ghost.contracts} MNQ": 2.0 * cfg.ghost.contracts})
    print(send_report(rt, force=True).replace("`", ""))


if __name__ == "__main__":
    main()
