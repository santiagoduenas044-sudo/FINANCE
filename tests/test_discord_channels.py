"""One Discord channel per set up: created by the bot, every message of a set
up goes to its own channel, the rest stays in the general one."""
import json

import pytest

from signal_engine.output import discord_channels as dch
from signal_engine.output.events import OutputEvent


class FakeDiscord:
    """The few REST calls create_channels makes, in memory."""

    def __init__(self):
        self.channels, self.hooks, self.calls, self.next = [], {}, [], 100

    def __call__(self, method, path, body=None):
        self.calls.append((method, path))
        if path.startswith("/channels/") and path.endswith("/webhooks"):
            ch = path.split("/")[2]
            if method == "GET":
                return self.hooks.get(ch, [])
            self.next += 1
            hook = {"id": str(self.next), "token": f"tok{self.next}", "name": body["name"]}
            self.hooks.setdefault(ch, []).append(hook)
            return hook
        if method == "DELETE" and path.startswith("/channels/"):
            self.channels = [c for c in self.channels if c["id"] != path.split("/")[2]]
            return None
        if method == "PATCH" and path.startswith("/channels/"):
            ch = next(c for c in self.channels if c["id"] == path.split("/")[2])
            ch.update(body)
            return ch
        if method == "GET" and path.startswith("/channels/"):
            return {"guild_id": "g1"}
        if path == "/guilds/g1/channels":
            if method == "GET":
                return list(self.channels)
            self.next += 1
            ch = {"id": str(self.next), **body}
            self.channels.append(ch)
            return ch
        raise AssertionError(path)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_CHANNEL_ID", "555")
    dch._cache.update({"mtime": None, "data": {}})
    return tmp_path / "discord_channels.json"


def test_the_bot_makes_one_channel_per_set_up_that_is_on(store):
    api = FakeDiscord()
    r = dch.create_channels(api=api, path=store)
    on = [s for s in dch._channels() if s["on"] and not s.get("shared")]
    assert r["total"] == len(on) and len(r["made"]) == len(on)
    names = [c["name"] for c in api.channels if c["type"] == 0]
    assert "set-up-1-fvg-15" in names and "set-up-5-fvg-15-calma" in names
    assert not any("apertura" in n or "fvg-1-" in n or "fvg-1h" in n for n in names)      # retired
    assert all(c["parent_id"] == api.channels[0]["id"] for c in api.channels if c["type"] == 0)
    saved = json.loads(store.read_text())
    assert saved["setups"]["5"]["webhook"].startswith("https://discord.com/api/webhooks/")
    # again: nothing new, nothing duplicated
    before = len(api.channels)
    assert dch.create_channels(api=api, path=store)["made"] == []
    assert len(api.channels) == before


def test_two_set_ups_share_a_channel(store):
    api = FakeDiscord()
    # Set up 10 already had its own, with its old messages
    api.channels = [{"id": "1", "type": 4, "name": dch.CATEGORY}, {"id": "2", "type": 0, "name": "set-up-10-fvg-15-vwap", "parent_id": "1"}]
    store.write_text(json.dumps({"setups": {"10": {"channel": "2", "name": "set-up-10-fvg-15-vwap", "webhook": "https://ten"}}}))
    assert dch.webhook_for(10, store) == "https://ten" and dch.webhook_for(30, store) is None
    r = dch.create_channels(api=api, path=store)
    names = [c["name"] for c in api.channels]
    assert "TENDENCIA + FVG 15" in r["made"] and "tendencia-fvg-15" in names and not r["deleted"]
    assert "set-up-10-fvg-15-vwap" in names and not any(n.startswith("set-up-30") for n in names)
    dch._cache.update({"mtime": None, "data": {}})
    both = dch.webhook_for("juntos", store)
    assert both and dch.webhook_for(10, store) == dch.webhook_for(30, store) == both != dch.webhook_for(29, store)
    rows = {x["n"]: x["channel"] for x in dch.status(store)["rows"]}
    assert rows[10] == rows[30] == rows["juntos"] == "tendencia-fvg-15" and rows[29] == "set-up-29-tendencia"


def test_messages_go_to_their_set_up(store):
    def note(key):
        return OutputEvent.from_note("t", "x", 1, key)
    assert dch.setup_of(note("setup:zonas_1m_noche:abc:open"), 1) == 4
    assert dch.setup_of(note("setup:apertura_30m:close:APERTURA-2026-10-07"), 2) == 6
    assert dch.setup_of(OutputEvent.from_trade_opened({"signal_id": "s"}), 1) == 1
    assert dch.setup_of(OutputEvent.from_trade_idea({"event": "idea", "zone_id": "z"}), 1) == 1
    assert dch.setup_of(note("open:APERTURA-2026-10-07"), 2) == 2        # ORBIT itself
    assert dch.setup_of(note("verse:2026-10-07"), 1) is None             # general channel
    assert dch.setup_of(OutputEvent.from_daily_record("x", "2026-10-07"), 1) is None


def test_adapter_writes_in_the_set_up_channel_or_the_general_one(monkeypatch):
    from signal_engine.config.schema import DiscordOutputConfig
    from signal_engine.output.discord import DiscordOutputAdapter
    sent = []
    a = DiscordOutputAdapter(DiscordOutputConfig(enabled=True), webhook_url="https://general",
                             transport=lambda url, data, t: sent.append(url) or 204,
                             sleep=lambda s: None,
                             route=lambda e: "https://set-up-4" if "setup:" in e.dedup_key else None)
    a.emit(OutputEvent.from_note("t", "x", 1, "setup:zonas_1m_noche:abc:open"))
    a.emit(OutputEvent.from_daily_record("hoy", "2026-10-07"))
    assert sent == ["https://set-up-4", "https://general"]


def test_missing_permissions_say_how_to_fix_it(store):
    def no(method, path, body=None):
        raise dch.ChannelError("Al bot le falta permiso. En Discord: Ajustes del servidor → Roles")
    with pytest.raises(dch.ChannelError, match="Gestionar|permiso"):
        dch.create_channels(api=no, path=store)
    assert "permiso" in dch.status(store)["error"]


def test_history_goes_to_each_set_up_channel(store):
    store.write_text(json.dumps({"setups": {"4": {"webhook": "https://hook4", "name": "set-up-4"}}}))
    T = [{"src": "ghost:zonas_1m_noche", "day": f"2026-10-0{i % 9 + 1}", "net_usd": 805.0 if i % 2 else -330.0,
          "opened_at": "2026-10-06T21:30:00-04:00", "side": "LONG", "entry": 1.0, "exit": 2.0, "why": "TP2"}
         for i in range(20)]
    log = {"sources": [{"id": "ghost:zonas_1m_noche", "setup": 4, "name": "Set up 4 · FVG 1",
                        "kind": "variant"},
                       {"id": "ghost:zonas_1m", "setup": 3, "name": "Set up 3 · FVG 1 DÍA", "kind": "variant"}],
           "trades": T}
    posts = []
    sent = dch.send_history(log, post=lambda url, p: posts.append((url, p)) or 204, path=store, pause=0)
    assert sent == {"4": {"trades": 20, "messages": 3}}               # no channel for 3: skipped
    assert all(url == "https://hook4" for url, _ in posts)
    head = posts[0][1]["embeds"][0]
    assert head["title"] == "📒 Historial · Set up 4 · FVG 1"
    assert "20 trades · ganó 10 · +$4,750" in head["description"]
    assert "✅ 06-10 21:30 · COMPRA 1.00 → 2.00 · objetivo · **+$805**" in posts[1][1]["embeds"][0]["description"]


def test_channels_with_the_old_name_are_renamed(store):
    api = FakeDiscord()
    dch.create_channels(api=api, path=store)
    old = next(c for c in api.channels if c.get("name") == "set-up-5-fvg-15-calma")
    old["name"] = "set-up-5-iman-15-calma"                                # as it was made on 9-oct
    dch.create_channels(api=api, path=store)
    assert old["name"] == "set-up-5-fvg-15-calma"
    assert ("PATCH", f"/channels/{old['id']}") in api.calls


def test_channels_of_retired_set_ups_are_deleted(store, monkeypatch):
    api = FakeDiscord()
    dch.create_channels(api=api, path=store)
    cat = api.channels[0]["id"]
    # as left by an older version: Set up 4's channel and one the owner made by hand
    api.channels += [{"id": "900", "type": 0, "name": "set-up-4-fvg-1", "parent_id": cat},
                     {"id": "901", "type": 0, "name": "charla", "parent_id": cat},
                     {"id": "902", "type": 0, "name": "set-up-4-fvg-1", "parent_id": "otra"}]
    r = dch.create_channels(api=api, path=store)
    assert r["deleted"] == ["Set up 4 · FVG 1"]
    names = {(c["name"], c.get("parent_id")) for c in api.channels}
    assert ("charla", cat) in names and ("set-up-4-fvg-1", "otra") in names   # never anyone else's
    assert ("set-up-4-fvg-1", cat) not in names
    assert "4" not in json.loads(store.read_text())["setups"]
    assert all(row["n"] != 4 for row in dch.status(store)["rows"])          # gone from Sistema
    assert dch.create_channels(api=api, path=store)["deleted"] == []         # nothing more to do


def test_stocks_get_their_own_channel_and_nothing_else_is_touched(store):
    api = FakeDiscord()
    api("POST", "/guilds/g1/channels", {"name": "Set ups", "type": 4})
    api("POST", "/guilds/g1/channels", {"name": "set-up-14-fvg-1h", "type": 0, "parent_id": "101"})
    r = dch.create_channels(api=api, path=store, only=dch.STOCKS)
    names = {c["name"] for c in api.channels}
    assert r["made"] == ["Acciones swing"] and r["deleted"] == []
    assert names == {"Set ups", "set-up-14-fvg-1h", "acciones-swing"}
    ev = OutputEvent.from_note("t", "x", 1, "swing:3")
    assert dch.webhook_for(dch.setup_of(ev, 1), store).startswith("https://discord.com/api/webhooks/")
    assert next(x for x in dch.status(store)["rows"] if x["n"] == dch.STOCKS)["channel"] == "acciones-swing"
