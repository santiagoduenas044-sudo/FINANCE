"""!mail: the record by e-mail, with the PDF and the trades as CSV."""
import smtplib

import pytest

from signal_engine.output import mailer
from signal_engine.output.discord_bot import build_reply, command_of

LOG = {"sources": [
    {"id": "ghost", "setup": 1, "setup_label": "Set up 1 · FVG 15", "kind": "main", "current": "v8"},
    {"id": "ghost:a", "setup": 5, "name": "Set up 5 · FVG 15 CALMA", "kind": "variant", "enabled": True},
    {"id": "ghost:c", "setup": 4, "name": "Set up 4 · FVG 1", "kind": "variant", "retired": True}],
    "trades": [
    {"src": "ghost", "version": "v8", "day": "2026-11-09", "net_usd": 2750.0, "pts": 275.47,
     "side": "LONG", "entry": 27342.0, "exit": 27686.29, "why": "TP2",
     "opened_at": "2026-11-09T09:30:00-05:00", "closed_at": "2026-11-09T11:00:00-05:00"},
    {"src": "ghost:a", "day": "2026-11-09", "net_usd": 3438.0, "pts": 344.29,
     "side": "LONG", "entry": 27342.0, "exit": 27686.29, "why": "TP2",
     "opened_at": "2026-11-09T09:30:00-05:00", "closed_at": "2026-11-09T11:00:00-05:00"},
    {"src": "ghost:c", "day": "2026-10-20", "net_usd": -363.0, "pts": -35.75, "side": "LONG",
     "entry": 29670.5, "exit": 29634.75, "why": "STOP",
     "opened_at": "2026-10-20T04:44:00-04:00", "closed_at": "2026-10-20T05:00:00-04:00"}]}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("MAIL_USER", "MAIL_PASSWORD", "MAIL_TO", "MAIL_SMTP_HOST", "MAIL_SMTP_PORT"):
        monkeypatch.delenv(k, raising=False)
    mailer._last_sent = 0.0


def test_commands_in_spanish_too():
    for c in ("!mail", "!correo", "!Correo", "!reporte", "!email"):
        assert command_of(c) == "mail"


def test_not_set_up_says_how():
    assert "ctl.sh correo" in mailer.send_report(object())
    assert mailer.settings() is None


def test_csv_has_every_trade_with_its_set_up():
    rows = mailer.trades_csv(LOG).decode("utf-8-sig").splitlines()
    assert rows[0].startswith("Set up,Nombre,Prendido,Fecha,Hora ET")
    assert len(rows) == 1 + 3
    assert any(r.startswith("4,Set up 4 · FVG 1,no,2026-10-20,04:44,COMPRA") for r in rows)
    assert any(r.startswith("5,Set up 5 · FVG 15 CALMA,sí,2026-11-09,09:30") and r.endswith("3438.0")
               for r in rows)


def test_message_has_the_pdf_and_the_csv():
    msg = mailer.build_message(LOG, "yo@gmail.com", "yo@gmail.com")
    names = [p.get_filename() for p in msg.iter_attachments()]
    assert any(n.endswith(".pdf") for n in names) and any(n.endswith(".csv") for n in names)
    pdf = next(p for p in msg.iter_attachments() if p.get_filename().endswith(".pdf"))
    assert pdf.get_content().startswith(b"%PDF")
    body = msg.get_body().get_content()
    assert "Set up 5 · FVG 15 CALMA" in body and "**" not in body
    assert "Apagados: 4" in body


class _SMTP:
    sent = []

    def __init__(self, host, port, context=None, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, pw):
        if pw != "abcdabcdabcdabcd":
            raise smtplib.SMTPAuthenticationError(535, b"bad")

    def send_message(self, msg):
        _SMTP.sent.append(msg)


def test_sends_to_the_owner_and_pauses(monkeypatch):
    import signal_engine.api.bots as bots
    monkeypatch.setattr(bots, "trade_log", lambda rt: LOG)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _SMTP)
    monkeypatch.setenv("MAIL_USER", "santiago@gmail.com")
    monkeypatch.setenv("MAIL_PASSWORD", "abcd abcd abcd abcd")         # as Google shows it
    _SMTP.sent.clear()
    reply = build_reply("!mail", object())
    assert reply.startswith("📧 Listo") and "s******o@gmail.com" in reply
    assert "abcd" not in reply
    assert _SMTP.sent and _SMTP.sent[0]["To"] == "santiago@gmail.com"
    assert "Intenta de nuevo en" in mailer.send_report(object())       # not twice in a row
    assert len(_SMTP.sent) == 1


def test_wrong_password_says_app_password(monkeypatch):
    import signal_engine.api.bots as bots
    monkeypatch.setattr(bots, "trade_log", lambda rt: LOG)
    monkeypatch.setattr(smtplib, "SMTP_SSL", _SMTP)
    monkeypatch.setenv("MAIL_USER", "santiago@gmail.com")
    monkeypatch.setenv("MAIL_PASSWORD", "mi-contraseña-normal")
    reply = mailer.send_report(object())
    assert "contraseña de aplicación" in reply and "normal" in reply
    assert "mi-contraseña" not in reply
