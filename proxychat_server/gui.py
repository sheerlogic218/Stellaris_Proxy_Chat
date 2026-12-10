"""The central server's window: a trial server on this PC, for clients on a private network (ZeroTier).

  python -m proxychat_server --gui        (start_server_gui.bat)

It's the bot's window (proxychat_bot/gui.py) running the server instead: the
server bot and the relay-facing API together, on the window's worker thread. The
game's events come from clients on other PCs (start_client.bat), not from this
PC's game.log.

Handing over from the local bot and back:
- It runs the same config*.toml, and keeps the campaign in that config's own state
  file. So it carries on from where the local bot stopped, and the local bot can
  carry on from where this stopped. Just never run both at once.
- The clients' keys and their queued events are in server-<config>.db.

Two things keep a real Discord server safe here:
- It always runs in trial mode (dev_guild), so it never leaves a server that isn't
  approved, and registers commands only in the config's own server.
- It never forgets old campaigns (a real central server does, after 30 days).
"""

import asyncio
import errno
import logging
import shutil
import subprocess
import time
import tkinter as tk
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import messagebox, ttk

from proxychat_bot import gui as bot_gui
from proxychat_bot import status
from proxychat_bot.config import PROJECT_DIR, load_config, startup_problems, token_source
from proxychat_bot.gui import App, BotRunner, StartError, save_settings
from proxychat_core.names import clean_name
from proxychat_core.state import FileBackend

from . import api, db
from .config import ApiConfig, ServerConfig
from .serverbot import ServerBot

log = logging.getLogger("proxychat.gui")

PORT = 18080                  # the client's window has the same default
HEALTH_PORT = 18081
LOCALHOST = "127.0.0.1"
CONNECTED_SECONDS = 90        # a client heard from this recently is connected (it calls every 30 s)
ACTOR = "window"


# ---- the config, and the database it makes ---------------------------------------

def config_label(path):
    """config.stellaris-server.toml -> stellaris-server"""
    return Path(path).stem.removeprefix("config.")


def database_path(config_path):
    return PROJECT_DIR / f"server-{config_label(config_path)}.db"


def prepare(conn, cfg, label):
    """Make the database match the config: one approved guild with one slot, for its category."""
    row = db.guild(conn, cfg.guild_id)
    if row is None or row["status"] != "approved":
        db.approve_guild(conn, cfg.guild_id, ACTOR, max_slots=1, note=label)
        row = db.guild(conn, cfg.guild_id)
    if set(db.admin_roles(row)) != set(cfg.admin_role_ids):
        db.set_admin_roles(conn, cfg.guild_id, cfg.admin_role_ids, ACTOR)
    slots = db.slots_of(conn, cfg.guild_id)
    if slots:
        # Keep the slot (clients are paired to it), and follow any change to the config
        conn.execute("UPDATE slots SET category_id = ?, commands_channel = ?, announce_channel_id = ? "
                     "WHERE slot_id = ?", (cfg.category_id, cfg.commands_channel, cfg.announce_channel_id,
                                           slots[0]["slot_id"]))
        return slots[0]["slot_id"]
    return db.add_slot(conn, cfg.guild_id, cfg.category_id, label, ACTOR, commands_channel=cfg.commands_channel,
                       announce_channel_id=cfg.announce_channel_id)


def back_up_state(state_path, today=None):
    """Copy the campaign's state file once a day, before the server first writes to it."""
    state_path = Path(state_path)
    if not state_path.exists():
        return None
    copy = state_path.with_name(f"{state_path.stem}.before-server-{today or time.strftime('%Y%m%d')}.json")
    if copy.exists():
        return None
    shutil.copy2(state_path, copy)
    return copy


class TrialServerBot(ServerBot):
    """The server bot with its one slot's state in the local bot's state file."""

    def __init__(self, scfg, conn, state_path, guild_id):
        self.state_path = state_path
        super().__init__(scfg, conn, dev_guild=guild_id)

    def slot_backend(self, slot_id):
        return FileBackend(self.state_path)

    def run_retention(self):
        db.purge(self.conn)   # old queue and log rows only: campaigns are the user's to keep


# ---- addresses to listen on --------------------------------------------------------

def parse_ipconfig(text):
    """[(IPv4 address, adapter name)] from ipconfig's output."""
    found, adapter = [], ""
    for line in text.splitlines():
        if line and not line[0].isspace():
            adapter = line.strip().rstrip(":")
        elif "IPv4" in line and ":" in line:
            ip = line.split(":", 1)[1].split("(")[0].strip()
            if not ip.startswith("169.254."):
                found.append((ip, adapter))
    return found


def listen_choices(found):
    """What to offer: ZeroTier addresses (any other network would see the traffic unencrypted), then this PC."""
    zerotier = [f"{ip}  ({name[name.index('ZeroTier'):]})" for ip, name in found if "ZeroTier" in name]
    return zerotier + [f"{LOCALHOST}  (this PC only)"]


def local_addresses():
    windows = hasattr(subprocess, "CREATE_NO_WINDOW")
    try:
        out = subprocess.run(["ipconfig"], capture_output=True, timeout=10,
                             creationflags=subprocess.CREATE_NO_WINDOW if windows else 0).stdout
    except (OSError, subprocess.SubprocessError):
        log.warning("Couldn't list this PC's network addresses")
        return []
    return parse_ipconfig(out.decode("oem" if windows else "utf-8", "replace"))


def listen_problem(e, host, port):
    if e.errno in (errno.EADDRINUSE, 10048):
        return f"port {port} (or {HEALTH_PORT}) is already in use. Is the server already running in another window?"
    if e.errno in (errno.EADDRNOTAVAIL, 10049):
        return f"{host} isn't one of this PC's addresses right now. Is ZeroTier connected?"
    return f"couldn't listen on {host}:{port}: {e}"


# ---- what the window shows -----------------------------------------------------------

@dataclass
class ClientRow:
    key_id: str
    name: str
    state: str          # "Hosting", "Connected", "Not connected" or "Revoked"
    paired: int
    last_seen: int | None


@dataclass
class ServerSnapshot(status.Snapshot):
    clients: list[ClientRow] = field(default_factory=list)
    host: str = ""      # the client feeding the game right now
    no_slot: bool = False


def client_rows(conn, at=None):
    at = db.now() if at is None else at
    rows = []
    for r in db.relays(conn):
        lease = db.lease_of(conn, r["slot_id"])
        if r["revoked_at"] is not None:
            state = "Revoked"
        elif lease is not None and lease["key_id"] == r["key_id"] and lease["expires_at"] >= at:
            state = "Hosting"
        elif r["last_seen"] and at - r["last_seen"] <= CONNECTED_SECONDS:
            state = "Connected"
        else:
            state = "Not connected"
        rows.append(ClientRow(r["key_id"], clean_name(r["label"]), state, r["created_at"], r["last_seen"]))
    return rows


async def server_snapshot(bot):
    """Run it on the bot's event loop."""
    if len(bot.slots) != 1:   # removed with /proxychat slot remove
        return ServerSnapshot(connected=bot.connected, no_slot=True)
    snap = ServerSnapshot(**vars(await status.bot_snapshot(bot)))
    snap.clients = client_rows(bot.conn)
    snap.host = next((c.name for c in snap.clients if c.state == "Hosting"), "")
    return snap


def server_banner(running, snap, error, address):
    """(colour, text) for the banner: the bot's, plus whether a client is sending."""
    if not running:
        return (status.RED, f"Can't start: {error}") if error else (status.GREY, "Not running. Press Start server.")
    if snap is not None and snap.no_slot:
        return status.RED, "The slot was removed in Discord. Restart the server to make it again."
    colour, text = status.banner(running, snap)
    if snap is None or not snap.connected or colour == status.RED:
        return colour, text
    if not snap.host:
        if not any(c.state != "Revoked" for c in snap.clients):
            return status.AMBER, f"Listening on {address}. No client is paired yet: press New pairing code."
        return status.AMBER, f"Listening on {address}. Waiting for a client to start sending."
    if snap.game_key is None:
        return status.BLUE, f"{snap.host} is connected. Waiting for their game."
    return colour, f"{text} Client: {snap.host}."


class ServerRunner(BotRunner):
    """The server bot and the API, on the window's worker thread."""

    def __init__(self, cfg, label, db_path, host, port):
        super().__init__(cfg)
        self.label, self.db_path, self.host, self.port = label, db_path, host, port

    async def _serve(self):
        self.loop = asyncio.get_running_loop()
        conn = db.connect(self.db_path)
        try:
            prepare(conn, self.cfg, self.label)
            # The API first: if its port is taken (another server window), Discord is never touched
            try:
                stop_api = await api.start(ApiConfig(self.db_path, self.host, self.port, HEALTH_PORT))
            except OSError as e:
                raise StartError(listen_problem(e, self.host, self.port)) from None
            try:
                copy = back_up_state(self.cfg.state_path)
                if copy is not None:
                    log.info("Backed up the campaign to %s", copy.name)
                scfg = ServerConfig(self.db_path, self.cfg.token, public_url=f"http://{self.host}:{self.port}")
                self.bot = TrialServerBot(scfg, conn, self.cfg.state_path, self.cfg.guild_id)
                async with self.bot:
                    await self.bot.start(self.cfg.token)
            finally:
                await stop_api()
        finally:
            conn.close()

    def snapshot(self):
        return self.submit(server_snapshot(self.bot)) if self.bot is not None else None


# ---- the window ------------------------------------------------------------------------

CLIENT_COLUMNS = [("name", "Client", 220), ("state", "State", 140), ("seen", "Last heard from", 160),
                  ("paired", "Paired", 160), ("key", "Key", 200)]


def when(ts):
    return time.strftime("%d %b %H:%M", time.localtime(ts)) if ts else "never"


class ServerApp(App):
    TITLE = "Proxy Chat central server (trial)"
    WHAT = "server"
    GAME_FIELDS = ["Listening on", "Client", *(f for f in App.GAME_FIELDS if f != "game.log")]

    # ---- layout ----

    def _build_choices(self, bar):
        ttk.Label(bar, text="Config:").pack(side="left")
        self.config_var = tk.StringVar()
        self.config_box = ttk.Combobox(bar, textvariable=self.config_var, state="readonly", width=28)
        self.config_box.pack(side="left", padx=(4, 4))
        self.config_box.bind("<<ComboboxSelected>>", lambda e: self.on_config_changed())
        ttk.Button(bar, text="Open config", command=self.open_config).pack(side="left", padx=(0, 12))

        row = ttk.Frame(self.root, padding=(8, 0, 8, 6))
        row.pack(fill="x")
        ttk.Label(row, text="Listen on:").pack(side="left")
        self.listen_var = tk.StringVar()
        self.listen_box = ttk.Combobox(row, textvariable=self.listen_var, state="readonly", width=48,
                                       postcommand=self.scan_addresses)
        self.listen_box.pack(side="left", padx=(4, 4))
        self.listen_box.bind("<<ComboboxSelected>>", lambda e: self.save_address())
        ttk.Label(row, text=f"port {PORT}").pack(side="left", padx=(0, 12))
        self.pair_btn = ttk.Button(row, text="New pairing code...", command=self.new_code)
        self.pair_btn.pack(side="left")

    def _build_extra_tabs(self):
        self.clients = self._tree("Clients", CLIENT_COLUMNS)
        buttons = ttk.Frame(self.clients.master)
        buttons.pack(side="bottom", fill="x", pady=(6, 0), before=self.clients)
        self.revoke_btn = ttk.Button(buttons, text="Revoke client...", command=self.revoke)
        self.revoke_btn.pack(side="left")

    # ---- choices ----

    def load_choices(self):
        super().load_choices()
        self.scan_addresses()
        saved = self.settings.get("server_address")
        values = self.listen_box["values"]
        self.listen_var.set(next((v for v in values if v.split()[0] == saved), values[0]))

    def scan_addresses(self):
        self.listen_box["values"] = listen_choices(local_addresses())

    def save_address(self):
        self.settings["server_address"] = self.address()
        save_settings(self.settings)

    def address(self):
        return self.listen_var.get().split()[0]

    def lock_choices(self, running):
        for box in (self.config_box, self.listen_box):
            box.configure(state="disabled" if running else "readonly")

    # ---- starting ----

    def make_runner(self):
        path = self.config_path()
        if path is None:
            raise StartError("no config*.toml in the Proxy Chat folder. Copy config.example.toml to config.toml.")
        cfg = load_config(path)
        self.fields["Token"].set(f"Set (from {token_source(path)})" if cfg.token else "Missing")
        problems = startup_problems(cfg, path)
        if not cfg.category_id:
            problems.append(f"the server needs category_id set in {path.name} (a category's name isn't enough)")
        if problems:
            raise StartError("; ".join(problems))
        log.info("Starting the server with %s, on %s:%s", path.name, self.address(), PORT)
        return ServerRunner(cfg, config_label(path), database_path(path), self.address(), PORT)

    # ---- clients ----

    def _db(self):
        return closing(db.connect(self.runner.db_path))

    def new_code(self):
        if not self.running:
            return
        with self._db() as conn:
            slots = db.slots_of(conn, self.runner.cfg.guild_id)
            if not slots:
                return
            code = db.new_pairing_code(conn, self.runner.cfg.guild_id, slots[0]["slot_id"], 0)
        dialog = tk.Toplevel(self.root)
        dialog.title("Pair a client")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        ttk.Label(dialog, padding=(12, 12, 12, 6), wraplength=420, justify="left",
                  text="On the other PC, open the Proxy Chat client (start_client.bat), enter these and press "
                       f"Pair. The code works once, for {db.PAIRING_SECONDS // 60} minutes.").pack(fill="x")
        grid = ttk.Frame(dialog, padding=(12, 0, 12, 6))
        grid.pack(fill="x")
        for i, (name, value) in enumerate((("Host IP", self.runner.host), ("Port", str(self.runner.port)),
                                           ("Pairing code", code))):
            ttk.Label(grid, text=name + ":").grid(row=i, column=0, sticky="w", pady=2)
            entry = ttk.Entry(grid, width=22, font=("Consolas", 11))
            entry.insert(0, value)
            entry.configure(state="readonly")
            entry.grid(row=i, column=1, sticky="w", padx=(8, 0), pady=2)
        ttk.Button(dialog, text="Close", command=dialog.destroy).pack(anchor="e", padx=12, pady=(0, 12))

    def revoke(self):
        chosen = self.clients.selection()
        if not chosen or not self.running:
            return
        values = self.clients.item(chosen[0], "values")
        name, key_id = values[0], values[-1]
        if not messagebox.askyesno("Revoke client", f"Stop {name} sending anything? It'll need a new "
                                                    "pairing code to connect again."):
            return
        with self._db() as conn:
            if db.revoke_relay(conn, key_id, ACTOR):
                log.info("Revoked the client %s", name)

    # ---- refreshing ----

    def banner_text(self, running, snap):
        address = f"{self.runner.host}:{self.runner.port}" if running else ""
        return server_banner(running, snap, self.last_error, address)

    def update_view(self):
        super().update_view()
        self.pair_btn.configure(state="normal" if self.running and self.snap is not None else "disabled")
        self.revoke_btn.configure(state="normal" if self.running and self.clients.selection() else "disabled")

    def fill_overview(self, snap):
        super().fill_overview(snap)
        self.fields["Listening on"].set(f"{self.runner.host}:{self.runner.port}" if snap is not None else "-")
        self.fields["Client"].set((snap.host or "none sending") if snap is not None else "-")

    def fill_tables(self, snap):
        super().fill_tables(snap)
        rows = [((c.name, c.state, when(c.last_seen), when(c.paired), c.key_id), ())
                for c in (snap.clients if snap is not None else [])]
        tree = self.clients
        chosen = {tree.item(i, "values")[-1] for i in tree.selection()}
        self._fill(tree, rows)
        # A refresh rebuilds the rows: keep the same client selected
        keep = [i for i in tree.get_children() if tree.item(i, "values")[-1] in chosen]
        if set(keep) != set(tree.selection()):
            tree.selection_set(keep)


def main():
    bot_gui.main(ServerApp)
