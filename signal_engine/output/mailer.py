"""The record by e-mail (`!mail` on Discord, or `ctl.sh correo probar`).

One message to the operator's own address with:
  - the day's text (every set up on, today and total) in the body;
  - the PDF of every set up with all its trades (the same as the dashboard's
    PDF button);
  - the same trades as a CSV, to open in Excel or Numbers.

Sent with plain SMTP over SSL (Gmail: smtp.gmail.com:465 and an "app
password"). Everything comes from .env on the Mac, written by
`bash deploy/macos/ctl.sh correo`:

    MAIL_USER      the account that sends (e.g. your Gmail)
    MAIL_PASSWORD  its app password — a secret: never logged, never echoed
    MAIL_TO        who receives it (default: MAIL_USER)
    MAIL_SMTP_HOST / MAIL_SMTP_PORT   default smtp.gmail.com / 465

The report only goes to MAIL_TO, so anyone typing !mail in the channel can
at most send the owner their own report; a short pause between sends keeps
it from being repeated over and over.
"""
from __future__ import annotations

import csv
import io
import logging
import os
import smtplib
import ssl
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from zoneinfo import ZoneInfo

log = logging.getLogger("signal_engine.output.mailer")

NY = ZoneInfo("America/New_York")
PAUSE_S = 120                       # between two sends
_last_sent = 0.0
_lock = threading.Lock()


def settings() -> dict | None:
    """SMTP settings from the environment, or None when not set up."""
    user = os.environ.get("MAIL_USER", "").strip()
    password = os.environ.get("MAIL_PASSWORD", "").strip().replace(" ", "")
    if not user or not password:
        return None
    try:
        port = int(os.environ.get("MAIL_SMTP_PORT", "") or 465)
    except ValueError:
        port = 465
    return {"user": user, "password": password,
            "to": os.environ.get("MAIL_TO", "").strip() or user,
            "host": os.environ.get("MAIL_SMTP_HOST", "").strip() or "smtp.gmail.com",
            "port": port}


def masked(address: str) -> str:
    """'santiago@gmail.com' -> 's******o@gmail.com' (what Discord shows)."""
    name, _, domain = address.partition("@")
    if len(name) <= 2:
        return f"{name[:1]}*@{domain}"
    return f"{name[0]}{'*' * (len(name) - 2)}{name[-1]}@{domain}"


_WHY = {"TP1": "objetivo", "TP2": "objetivo", "STOP": "stop", "EOD": "cierre 16:55",
        "EXPIRED": "cierre por tiempo", "MANUAL": "manual"}


def trades_csv(log_: dict) -> bytes:
    """Every closed trade of every set up (the version each bot uses now), one
    row each, in set up order then by date. Dollars after commissions."""
    from .record_pdf import setups_of
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Set up", "Nombre", "Prendido", "Fecha", "Hora ET", "Lado", "Entrada",
                "Salida", "Cómo salió", "Puntos", "Dólares"])
    for so, rows in setups_of(log_):
        on = not so.get("retired") and (so.get("kind") == "main" or so.get("enabled", True))
        for t in rows:
            o = t.get("opened_at")
            ts = None
            if o:
                try:
                    ts = datetime.fromisoformat(str(o)).astimezone(NY)
                except ValueError:
                    ts = None
            w.writerow([so["setup"], so.get("setup_label") or so.get("name"),
                        "sí" if on else "no",
                        ts.strftime("%Y-%m-%d") if ts else (t.get("day") or ""),
                        ts.strftime("%H:%M") if ts else "",
                        "COMPRA" if t.get("side") == "LONG" else "VENTA",
                        t.get("entry"), t.get("exit"),
                        _WHY.get(t.get("why") or "", (t.get("why") or "").lower()),
                        t.get("pts"), round(t.get("net_usd") or 0.0, 2)])
    return ("﻿" + out.getvalue()).encode("utf-8")      # BOM: Excel reads the accents


def build_message(log_: dict, sender: str, to: str, now=None) -> EmailMessage:
    """The e-mail: the day's text in the body, the PDF and the CSV attached."""
    from .record import day_message
    from .record_pdf import build_pdf
    now = now or datetime.now(NY)
    day = now.strftime("%Y-%m-%d")
    msg = EmailMessage()
    msg["Subject"] = f"Récord de los set ups · {day}"
    msg["From"] = sender
    msg["To"] = to
    body = day_message(log_, now).replace("**", "").replace("_", "")
    msg.set_content(body + "\n\nAdjuntos: el PDF con todos los trades de cada set up "
                    "(igual que el del dashboard) y los mismos trades en CSV para Excel.\n"
                    "Trading simulado en papel — no es consejo financiero.\n")
    msg.add_attachment(build_pdf(log_, now=now), maintype="application", subtype="pdf",
                       filename=f"record-set-ups-{day}.pdf")
    msg.add_attachment(trades_csv(log_), maintype="text", subtype="csv",
                       filename=f"trades-{day}.csv")
    return msg


def send(msg: EmailMessage, cfg: dict) -> None:
    ctx = ssl.create_default_context()
    if cfg["port"] == 465:
        with smtplib.SMTP_SSL(cfg["host"], cfg["port"], context=ctx, timeout=30) as s:
            s.login(cfg["user"], cfg["password"])
            s.send_message(msg)
    else:                                                    # 587: STARTTLS
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=30) as s:
            s.starttls(context=ctx)
            s.login(cfg["user"], cfg["password"])
            s.send_message(msg)


def send_report(runtime, *, force: bool = False) -> str:
    """Build and send the report; returns the line Discord answers with."""
    global _last_sent
    cfg = settings()
    if cfg is None:
        return ("📧 El correo no está configurado. En la Mac: "
                "`bash deploy/macos/ctl.sh correo`")
    with _lock:
        wait = PAUSE_S - (time.monotonic() - _last_sent)
        if wait > 0 and not force:
            return f"📧 Ya mandé uno hace poco. Intenta de nuevo en {int(wait) + 1} s."
        _last_sent = time.monotonic()
    try:
        from ..api.bots import trade_log
        msg = build_message(trade_log(runtime), cfg["user"], cfg["to"])
        send(msg, cfg)
    except smtplib.SMTPAuthenticationError:
        _last_sent = 0.0
        log.error("mail: login refused for the sending account")
        return ("📧 Gmail no aceptó la contraseña. Usa una *contraseña de aplicación*, "
                "no la normal: `bash deploy/macos/ctl.sh correo`")
    except Exception as exc:  # noqa: BLE001
        _last_sent = 0.0
        log.error("mail: send failed (%s)", type(exc).__name__)
        return f"📧 No pude mandar el correo ({type(exc).__name__}). Intenta de nuevo."
    log.info("mail: report sent")
    return f"📧 Listo: reporte enviado a {masked(cfg['to'])} (PDF con todos los trades + Excel)."
