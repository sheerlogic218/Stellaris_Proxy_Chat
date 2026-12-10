"""The central server's window and the client's window: what's behind them (no Discord, no real windows)."""

import asyncio
import json
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("tkinter")

from proxychat_bot import status
from proxychat_bot.config import load_config
from proxychat_core.state import Store
from proxychat_relay import config as relay_config
from proxychat_relay import gui as client_gui
from proxychat_relay.__main__ import pair
from proxychat_relay.client import RelayError, check_url
from proxychat_server import api, db
from proxychat_server import gui as server_gui
from proxychat_server.config import ApiConfig, ServerConfig
from proxychat_server.serverbot import STALE_GAME_SECONDS, host_instructions
from test_relay import K, World

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import make_client_zip  # noqa: E402

G = 5


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path)
    yield w
    w.server.close()


def config(tmp_path, **discord):
    """A local bot's config and campaign, as the server's window picks them up."""
    values = {"token": "t", "guild_id": G, "category_id": 100, "commands_channel": "", "admin_role_ids": [777], **discord}
    path = tmp_path / "config.example-game.toml"
    path.write_text("[discord]\n" + "\n".join(f"{k} = {json.dumps(v)}" for k, v in values.items())
                    + '\n[game]\nstate_path = "state.example-game.json"\n', encoding="utf-8")
    return load_config(path)


def campaign(cfg):
    store = Store(cfg.state_path)
    store.game(K).claims[42] = 1
    store.game("9-9-9").seen_at = 1.0    # an old campaign, last played decades ago
    store.current_key = K
    store.paused = True
    store.save()


def trial_bot(conn, cfg):
    server_gui.prepare(conn, cfg, "example-game")
    return server_gui.TrialServerBot(ServerConfig(Path("unused"), "token"), conn, cfg.state_path, cfg.guild_id)


@pytest.fixture
def conn(tmp_path):
    c = db.connect(tmp_path / "server.db")
    yield c
    c.close()


# ---- handing the campaign over -----------------------------------------------------

def test_the_server_carries_on_the_local_bots_campaign_and_hands_it_back(tmp_path, conn):
    cfg = config(tmp_path)
    campaign(cfg)
    bot = trial_bot(conn, cfg)
    slot = bot.only_slot()
    assert slot.store.current.claims == {42: 1} and slot.store.paused
    assert slot.settings.category_id == 100 and slot.settings.commands_channel == ""
    assert bot.guild_settings(G).admin_role_ids == (777,)

    slot.store.current.claims[43] = 2
    slot.store.save()
    assert Store.load(cfg.state_path).current.claims == {42: 1, 43: 2}   # what the local bot would load


def test_the_window_never_forgets_old_campaigns(tmp_path, conn):
    assert STALE_GAME_SECONDS > 0    # a real central server would drop this one
    cfg = config(tmp_path)
    campaign(cfg)
    bot = trial_bot(conn, cfg)
    bot.run_retention()
    assert set(Store.load(cfg.state_path).games) == {K, "9-9-9"}


def test_the_window_never_leaves_other_discord_servers(tmp_path, conn):
    bot = trial_bot(conn, config(tmp_path))
    left = []

    async def leave():
        left.append(1)
    asyncio.run(bot.refuse_guild(SimpleNamespace(id=99, name="Somewhere else", leave=leave)))
    assert bot.dev_guild == G and not left


def test_preparing_twice_keeps_the_slot_and_follows_the_config(tmp_path, conn):
    first = server_gui.prepare(conn, config(tmp_path), "example-game")
    second = server_gui.prepare(conn, config(tmp_path, category_id=200, admin_role_ids=[]), "example-game")
    assert first == second
    (row,) = db.slots_of(conn, G)
    assert row["category_id"] == 200 and db.admin_roles(db.guild(conn, G)) == ()


def test_the_campaign_is_backed_up_once_a_day(tmp_path):
    cfg = config(tmp_path)
    assert server_gui.back_up_state(cfg.state_path) is None      # no campaign yet
    campaign(cfg)
    copy = server_gui.back_up_state(cfg.state_path, "20261210")
    original = cfg.state_path.read_text(encoding="utf-8")
    cfg.state_path.write_text("{}", encoding="utf-8")
    assert server_gui.back_up_state(cfg.state_path, "20261210") is None
    assert copy.read_text(encoding="utf-8") == original


def test_config_label_and_database():
    assert server_gui.config_label("x/config.stellaris-server.toml") == "stellaris-server"
    assert server_gui.config_label("config.toml") == "config"
    assert server_gui.database_path("config.toml").name == "server-config.db"


# ---- where the server listens ---------------------------------------------------------

IPCONFIG = """
Windows IP Configuration

Unknown adapter ZeroTier One [0123456789abcdef]:

   Connection-specific DNS Suffix  . :
   Link-local IPv6 Address . . . . . : fe80::1%5
   IPv4 Address. . . . . . . . . . . : 10.20.30.40
   Subnet Mask . . . . . . . . . . . : 255.255.255.0

Ethernet adapter Ethernet 2:

   IPv4 Address. . . . . . . . . . . : 192.168.1.20(Preferred)

Wireless LAN adapter WiFi:

   Autoconfiguration IPv4 Address. . : 169.254.1.1
"""


def test_only_zerotier_and_this_pc_are_offered():
    found = server_gui.parse_ipconfig(IPCONFIG)
    assert [ip for ip, _ in found] == ["10.20.30.40", "192.168.1.20"]
    assert server_gui.listen_choices(found) == ["10.20.30.40  (ZeroTier One [0123456789abcdef])",
                                                "127.0.0.1  (this PC only)"]
    assert server_gui.listen_choices([]) == ["127.0.0.1  (this PC only)"]


def test_a_taken_port_is_explained_and_nothing_is_left_listening(tmp_path):
    async def go():
        a = ApiConfig(tmp_path / "a.db", "127.0.0.1", 0, 0)
        stop = await api.start(a)
        await stop()
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            with pytest.raises(OSError) as e:
                await api.start(ApiConfig(tmp_path / "a.db", "127.0.0.1", port, 0))
        finally:
            server.close()
        return server_gui.listen_problem(e.value, "127.0.0.1", port)
    assert "already in use" in asyncio.run(go())


# ---- the server's banner and client list --------------------------------------------------

def test_clients_and_who_is_hosting(world):
    cfg = world.pair("Alice")
    (row,) = server_gui.client_rows(world.conn)
    assert (row.name, row.state) == ("Alice", "Not connected")
    world.write_log(f"COMMS|{K}|1|2")
    world.relay(cfg).step()
    assert server_gui.client_rows(world.conn)[0].state == "Hosting"
    assert server_gui.client_rows(world.conn, db.now() + 1000)[0].state == "Not connected"
    db.revoke_relay(world.conn, cfg.key_id, "window")
    assert server_gui.client_rows(world.conn)[0].state == "Revoked"


def test_server_banner():
    def b(snap=None, running=True, error=None):
        return server_gui.server_banner(running, snap, error, "10.1.2.3:18080")
    S = server_gui.ServerSnapshot
    client = server_gui.ClientRow("k", "Alice", "Hosting", 0, 0)
    ok = {"connected": True, "guild_name": "Example Server"}
    assert b(running=False)[0] == status.GREY
    assert b(running=False, error="no token") == (status.RED, "Can't start: no token")
    assert b(S(**ok))[0] == status.AMBER and "No client is paired" in b(S(**ok))[1]
    assert "Waiting for a client" in b(S(**ok, clients=[client]))[1]
    assert b(S(**ok, clients=[client], host="Alice"))[0] == status.BLUE
    colour, text = b(S(**ok, clients=[client], host="Alice", game_key=K, last_date="2279.1.1"))
    assert colour == status.GREEN and "Alice" in text and "2279.1.1" in text
    assert b(S(connected=True, no_slot=True))[0] == status.RED
    assert b(S(**ok, refused="administrator"))[0] == status.RED       # Discord problems still come first


def test_snapshot_of_the_server(tmp_path, conn):
    cfg = config(tmp_path)
    campaign(cfg)
    bot = trial_bot(conn, cfg)
    bot.is_ready = lambda: False
    snap = asyncio.run(server_gui.server_snapshot(bot))
    assert snap.game_key == K and snap.paused and snap.clients == [] and snap.host == ""
    bot.slots = {}
    assert asyncio.run(server_gui.server_snapshot(bot)).no_slot


def test_proxychat_host_points_at_the_client_on_a_private_network():
    text = host_instructions("http://10.20.30.40:18080", "AAAA-BBBB-CCCC")
    assert "`10.20.30.40`" in text and "`18080`" in text and "python -m" not in text
    assert "python -m proxychat_relay" in host_instructions("https://x.ts.net", "AAAA-BBBB-CCCC")


# ---- the client's server address ------------------------------------------------------------

@pytest.mark.parametrize("host, port, url", [
    ("10.20.30.40", "18080", "http://10.20.30.40:18080"),
    (" 10.20.30.40 ", " 18080 ", "http://10.20.30.40:18080"),
    ("10.20.30.40:9000", "18080", "http://10.20.30.40:9000"),
    ("http://10.20.30.40:9000", "", "http://10.20.30.40:9000"),
    ("127.0.0.1", "18080", "http://127.0.0.1:18080"),
    ("fd00::1", "18080", "http://[fd00::1]:18080"),
    ("https://x.ts.net", "", "https://x.ts.net"),
])
def test_server_addresses(host, port, url):
    assert client_gui.server_url(host, port) == url


@pytest.mark.parametrize("host, port", [("", "18080"), ("8.8.8.8", "18080"), ("example.com", "80"),
                                        ("10.1.2.3", "x"), ("10.1.2.3", "99999"), ("http://example.com", "80")])
def test_bad_server_addresses(host, port):
    with pytest.raises((RelayError, ValueError)):
        client_gui.server_url(host, port)


def test_plain_http_to_private_addresses_is_only_for_the_window():
    with pytest.raises(RelayError):
        check_url("http://10.20.30.40:18080")
    with pytest.raises(RelayError):
        check_url("http://10.20.30.40:18080", allow_insecure_local=True)
    assert check_url("http://10.20.30.40:18080", allow_private=True) == "http://10.20.30.40:18080"


def test_saved_addresses_go_back_in_the_boxes():
    assert client_gui.split_url("http://10.20.30.40:18080") == ("10.20.30.40", "18080")
    host, port = client_gui.split_url("https://x.ts.net")
    assert client_gui.server_url(host, port) == "https://x.ts.net"


def test_checking_the_connection(world):
    assert client_gui.check_connection(world.server.url)[0]
    ok, text = client_gui.check_connection("http://127.0.0.1:9", 1)
    assert not ok and "port 9" in text


# ---- the client, against the real API -----------------------------------------------------------

def test_the_client_pairs_and_sends(world):
    path = world.tmp / "client" / "relay.toml"
    cfg, replaced = pair(client_gui.make_client(world.server.url), world.code(), "Alice", str(world.log), path, world.store)
    assert not replaced and relay_config.load(path) == cfg
    world.write_log(f"COMMS|{K}|1|2", f"COMMS|{K}|2|3")
    runner = client_gui.Runner(cfg, client_gui.make_client(cfg.server_url, cfg.key_id, world.store.get(cfg.key_id)))
    runner.cfg.poll_seconds = 0.02
    runner.start()
    try:
        for _ in range(200):
            if runner.relay.sent == 2:
                break
            runner.thread.join(0.02)
        assert runner.relay.sent == 2 and len(world.queued()) == 2
        assert client_gui.banner(runner.relay, cfg, True)[0] == client_gui.GREEN
    finally:
        runner.stop()
        runner.thread.join(10)
    assert not runner.running and runner.error is None
    assert db.lease_of(world.conn, world.slot) is None      # stopping freed the slot


def test_a_revoked_client_stops_and_says_why(world):
    cfg = world.pair()
    db.revoke_relay(world.conn, cfg.key_id, "window")
    runner = client_gui.Runner(cfg, client_gui.make_client(cfg.server_url, cfg.key_id, world.store.get(cfg.key_id)))
    runner.start()
    runner.thread.join(10)
    assert not runner.running and "revoked" in runner.error and "clock" in runner.error


def test_client_banner(tmp_path):
    cfg = SimpleNamespace(log_path=tmp_path / "game.log", slot="example-game")

    def b(**kw):
        return client_gui.banner(SimpleNamespace(**{"problem": None, "lease": "held", "seq": 0, **kw}), cfg, True)
    assert "Not paired" in client_gui.banner(None, None, False)[1]
    assert "Press Start" in client_gui.banner(None, cfg, True)[1]
    assert client_gui.banner(None, cfg, True, "Pairing failed") == (client_gui.RED, "Pairing failed")
    assert b(problem="Can't reach the server: timed out")[1] == "Can't reach the server: timed out. Retrying..."
    assert b(lease="denied")[0] == client_gui.AMBER and b(lease=None)[0] == client_gui.BLUE
    assert "start Stellaris" in b()[1]
    cfg.log_path.write_text("x", encoding="utf-8")
    assert "mod" in b()[1]
    assert b(seq=3) == (client_gui.GREEN, "Sending game events to example-game.")


# ---- the zip for the other PC ---------------------------------------------------------------------

def test_the_client_zip_has_only_the_client(tmp_path):
    names = zipfile.ZipFile(make_client_zip.build(tmp_path / "c.zip")).namelist()
    assert "ProxyChatClient/start_client.bat" in names and "ProxyChatClient/proxychat_relay/gui.py" in names
    assert "ProxyChatClient/requirements/relay.txt" in names
    assert not [n for n in names if "config.toml" in n or "state" in n and n.endswith(".json") or ".db" in n
                or "proxychat_bot" in n or "proxychat_server" in n]


def test_the_client_needs_no_discord_or_server_code():
    """What the zip leaves out, the client's window mustn't import."""
    import subprocess
    code = ("import sys\nfor m in ('discord', 'aiohttp', 'proxychat_bot', 'proxychat_server'): sys.modules[m] = None\n"
            "import proxychat_relay.gui, proxychat_relay.__main__")
    subprocess.run([sys.executable, "-c", code], check=True, cwd=Path(__file__).resolve().parent.parent)
