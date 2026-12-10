"""The host's window: start and stop the bot, and see what it's doing.

  python -m proxychat_bot --gui        (start_bot_gui.bat)

The bot runs on a worker thread with its own event loop. The window only reads
snapshots of it (status.py), built on that loop, and asks it to do the same things
the slash commands do: resync, session end and session start. Nothing here reads
out, edits or saves the Discord token: it's used only to start the bot.
"""

import asyncio
import json
import logging
import queue
import subprocess
import threading
import time
import tkinter as tk
from collections import defaultdict, deque
from pathlib import Path
from tkinter import messagebox, ttk

from proxychat_core.source import LocalLogSource
from proxychat_core.protocol import SweepEnd
from proxychat_core.state import Processor, Store

from . import status
from .config import PROJECT_DIR, config_files, load_config, startup_problems, token_source

log = logging.getLogger("proxychat.gui")

SETTINGS_PATH = PROJECT_DIR / "gui_settings.json"
LOG_LINES = 1000
SNAPSHOT_MS = 1000
LOG_MS = 200
COLOURS = {status.GREY: ("#e3e3e3", "#333333"), status.BLUE: ("#dce9f7", "#0b3d6e"),
           status.GREEN: ("#dcefdc", "#1d5b1d"), status.AMBER: ("#fbecc8", "#6b4a00"),
           status.RED: ("#f7d9d9", "#7a1212")}
LEVELS = {"Info": logging.INFO, "Warnings": logging.WARNING, "Errors": logging.ERROR}


# ---- running the bot off the window's thread ---------------------------------

class StartError(Exception):
    """Why the bot couldn't start, in words for the banner."""


class BotRunner:
    """The real bot, on its own thread and event loop."""

    dry_run = False

    def __init__(self, cfg):
        self.cfg = cfg
        self.bot = None
        self.loop = None
        self.error = None
        self.thread = threading.Thread(target=self._main, name="proxychat-bot", daemon=True)

    def start(self):
        self.thread.start()

    @property
    def running(self):
        return self.thread.is_alive()

    def _main(self):
        import discord
        try:
            asyncio.run(self._serve())
        except discord.LoginFailure:
            self.error = "Discord refused the token. Check it in the config or the environment variable."
        except discord.PrivilegedIntentsRequired:
            self.error = "Discord asked for privileged intents, which the bot doesn't use."
        except StartError as e:
            self.error = str(e)
        except Exception as e:
            log.exception("The bot stopped with an error")
            self.error = f"the bot stopped with an error: {e}"

    async def _serve(self):
        from .bot import ProxyChatBot
        self.loop = asyncio.get_running_loop()
        self.bot = ProxyChatBot(self.cfg, Store.load(self.cfg.state_path))
        async with self.bot:
            await self.bot.start(self.cfg.token)

    def submit(self, coro):
        """Run a coroutine on the bot's loop. Returns a concurrent Future, or None if not running."""
        if self.loop is None or self.bot is None or not self.running:
            coro.close()
            return None
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def snapshot(self):
        return self.submit(status.bot_snapshot(self.bot)) if self.bot is not None else None

    def stop(self):
        if self.bot is not None and self.loop is not None and self.running:
            asyncio.run_coroutine_threadsafe(self.bot.close(), self.loop)


class DryRunner:
    """Watches game.log as --dry-run does, without touching Discord or state.json."""

    dry_run = True

    def __init__(self, cfg):
        self.cfg = cfg
        self.error = None
        self.store = Store()     # in memory
        self.processor = Processor(self.store)
        self.last_event_at = None
        self.last_sweep_date = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._main, name="proxychat-dry-run", daemon=True)

    def start(self):
        self.thread.start()

    @property
    def running(self):
        return self.thread.is_alive()

    def _main(self):
        dry = logging.getLogger("proxychat.dry_run")
        source = LocalLogSource(self.cfg.log_path, self.cfg.poll_seconds)
        dry.info("Dry run: watching %s. Nothing is sent to Discord.", source.describe())
        first = True
        try:
            while not self._stop.is_set():
                batch = source.poll(first)
                first = False
                with self._lock:
                    for event in batch.events if batch else []:
                        dry.info("[%s] %s", event.date or "?", event.record)
                        for change in self.processor.feed(event.date, event.record):
                            dry.info("    -> %s", change)
                        if isinstance(event.record, SweepEnd):
                            self.last_sweep_date = event.date
                    if batch and not batch.replay:
                        self.last_event_at = time.time()
                self._stop.wait(self.cfg.poll_seconds)
        except Exception as e:
            log.exception("The dry run stopped with an error")
            self.error = f"the dry run stopped with an error: {e}"

    def snapshot(self):
        from concurrent.futures import Future
        future = Future()
        with self._lock:
            future.set_result(status.offline_snapshot(self.store, self.cfg.log_path,
                                                      self.last_event_at, self.last_sweep_date))
        return future

    def submit(self, coro):
        coro.close()
        return None

    def stop(self):
        self._stop.set()


class QueueHandler(logging.Handler):
    """Hands log records to the window's thread."""

    def __init__(self, q):
        super().__init__(logging.INFO)
        self.q = q
        self.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%H:%M:%S"))

    def emit(self, record):
        try:
            self.q.put_nowait((record.levelno, self.format(record)))
        except Exception:
            self.handleError(record)


def ago(when):
    if when is None:
        return "none since the bot started"
    seconds = max(0, int(time.time() - when))
    if seconds < 60:
        return f"{seconds} s ago"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    return time.strftime("%H:%M", time.localtime(when))


def load_settings():
    try:
        return json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(settings):
    try:
        SETTINGS_PATH.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    except OSError:
        log.warning("Couldn't save %s", SETTINGS_PATH.name)


# ---- the window -----------------------------------------------------------------

EMPIRE_COLUMNS = [("id", "Id", 40), ("name", "Empire", 170), ("ruler", "Ruler", 130),
                  ("player", "Controlled by", 100), ("claimed", "Claimed by", 150), ("quadrant", "Quadrant", 85),
                  ("comms", "Comms with", 200), ("federation", "Federation", 140), ("council", "Council", 60),
                  ("embassy", "Embassy", 150)]
CHANNEL_COLUMNS = [("name", "Channel", 190), ("kind", "Type", 100), ("inside", "In it now", 250),
                   ("hidden", "Hidden from", 330)]


class App:
    # The central server's window (proxychat_server/gui.py) changes these
    TITLE = "Proxy Chat bot"
    WHAT = "bot"
    DISCORD_FIELDS = ["Logged in as", "Server", "Category", "Commands channel",
                      "Announcements", "Permissions", "Token"]
    GAME_FIELDS = ["game.log", "Game key", "Last game date", "Last event",
                   "Last monthly sweep", "Session", "Galactic Community", "Player empires"]

    def __init__(self, root):
        self.root = root
        self.runner = None
        self.last_error = None
        self._restarting = False      # start again once the running bot has stopped
        self.snap = None
        self._snap_future = None
        self._action = None           # (future, title) of a session action in flight
        self.log_queue = queue.Queue()
        self.log_lines = deque(maxlen=LOG_LINES)
        self.settings = load_settings()
        self._sort = {}               # tree -> (column, reverse)
        self._rows = {}               # tree -> the rows last shown

        handler = QueueHandler(self.log_queue)
        root_logger = logging.getLogger()
        root_logger.addHandler(handler)
        root_logger.setLevel(logging.INFO)
        logging.getLogger("discord").setLevel(logging.WARNING)

        root.title(self.TITLE)
        root.geometry("1100x640")
        root.minsize(800, 480)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._build()
        self.load_choices()
        self.update_view()
        root.after(LOG_MS, self.drain_log)
        root.after(SNAPSHOT_MS, self.tick)

    # ---- layout -------------------------------------------------------------

    def _build(self):
        root = self.root
        self.banner = tk.Label(root, anchor="w", padx=12, pady=8, font=("Segoe UI", 11, "bold"))
        self.banner.pack(fill="x")

        bar = ttk.Frame(root, padding=(8, 6))
        bar.pack(fill="x")
        self._build_choices(bar)
        self.start_btn = ttk.Button(bar, text=f"Start {self.WHAT}", command=self.toggle)
        self.start_btn.pack(side="left", padx=(0, 4))
        self.restart_btn = ttk.Button(bar, text=f"Restart {self.WHAT}", command=self.restart)
        self.restart_btn.pack(side="left", padx=(0, 12))
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6)
        self.resync_btn = ttk.Button(bar, text="Resync now", command=self.resync)
        self.resync_btn.pack(side="left", padx=4)
        self.end_btn = ttk.Button(bar, text="End session...", command=self.end_session)
        self.end_btn.pack(side="left", padx=4)
        self.start_session_btn = ttk.Button(bar, text="Start session", command=self.start_session)
        self.start_session_btn.pack(side="left", padx=4)
        self.announce_btn = ttk.Button(bar, text="Announcement", command=self.toggle_announcement)
        self.announce_btn.pack(side="left", padx=4)

        self.tabs = ttk.Notebook(root)
        self.tabs.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.tabs.bind("<<NotebookTabChanged>>", lambda e: self._tab_changed())

        # Overview
        overview = ttk.Frame(self.tabs, padding=10)
        self.tabs.add(overview, text="Overview")
        self.fields = defaultdict(tk.StringVar)   # a name that isn't shown is still safe to set
        discord_box = ttk.LabelFrame(overview, text="Discord", padding=8)
        discord_box.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        game_box = ttk.LabelFrame(overview, text="Game", padding=8)
        game_box.grid(row=0, column=1, sticky="nsew")
        overview.columnconfigure(0, weight=1)
        overview.columnconfigure(1, weight=1)
        for box, names in ((discord_box, self.DISCORD_FIELDS), (game_box, self.GAME_FIELDS)):
            box.columnconfigure(1, weight=1)
            for i, name in enumerate(names):
                ttk.Label(box, text=name + ":", foreground="#555").grid(row=i, column=0, sticky="nw", pady=2)
                var = tk.StringVar(value="-")
                ttk.Label(box, textvariable=var, wraplength=380, justify="left").grid(
                    row=i, column=1, sticky="nw", padx=(8, 0), pady=2)
                self.fields[name] = var

        # Empires and voice channels
        self.empires = self._tree("Empires", EMPIRE_COLUMNS)
        self.empires.tag_configure("unclaimed", background="#fff4d6")
        self.channels = self._tree("Voice channels", CHANNEL_COLUMNS)
        self._build_extra_tabs()

        # Activity
        activity = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(activity, text="Activity")
        self.activity_tab = activity
        top = ttk.Frame(activity)
        top.pack(fill="x", pady=(0, 4))
        ttk.Label(top, text="Show:").pack(side="left")
        self.level_var = tk.StringVar(value="Info")
        level = ttk.Combobox(top, textvariable=self.level_var, values=list(LEVELS), state="readonly", width=10)
        level.pack(side="left", padx=4)
        level.bind("<<ComboboxSelected>>", lambda e: self.redraw_log())
        ttk.Button(top, text="Copy", command=self.copy_log).pack(side="left", padx=4)
        text_frame = ttk.Frame(activity)
        text_frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(text_frame, wrap="word", state="disabled", font=("Consolas", 9), height=10)
        scroll = ttk.Scrollbar(text_frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.tag_configure("warning", foreground="#8a5a00")
        self.log_text.tag_configure("error", foreground="#b00020")

    def _build_choices(self, bar):
        """What to start: the left end of the button bar."""
        ttk.Label(bar, text="Config:").pack(side="left")
        self.config_var = tk.StringVar()
        self.config_box = ttk.Combobox(bar, textvariable=self.config_var, state="readonly", width=32)
        self.config_box.pack(side="left", padx=(4, 4))
        self.config_box.bind("<<ComboboxSelected>>", lambda e: self.on_config_changed())
        self.open_config_btn = ttk.Button(bar, text="Open config", command=self.open_config)
        self.open_config_btn.pack(side="left", padx=(0, 12))
        self.dry_var = tk.BooleanVar(value=False)
        self.dry_check = ttk.Checkbutton(bar, text="Dry run (no Discord)", variable=self.dry_var)
        self.dry_check.pack(side="left", padx=(0, 12))

    def _build_extra_tabs(self):
        """Tabs between Voice channels and Activity (the server's window adds one)."""

    def _tree(self, title, columns):
        frame = ttk.Frame(self.tabs, padding=6)
        self.tabs.add(frame, text=title)
        tree = ttk.Treeview(frame, columns=[c for c, _, _ in columns], show="headings")
        for col, heading, width in columns:
            tree.heading(col, text=heading, command=lambda c=col, t=tree: self.sort_by(t, c))
            tree.column(col, width=width, anchor="w", stretch=True)
        scroll = ttk.Scrollbar(frame, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        return tree

    # ---- config -------------------------------------------------------------

    def load_choices(self):
        files = [p.name for p in config_files()]
        self.config_box["values"] = files
        last = self.settings.get("config")
        if last in files:
            self.config_var.set(last)
        elif files:
            self.config_var.set("config.toml" if "config.toml" in files else files[0])
        else:
            self.config_var.set("")
        self.on_config_changed(save=False)

    def config_path(self):
        name = self.config_var.get()
        return PROJECT_DIR / name if name else None

    def on_config_changed(self, save=True):
        path = self.config_path()
        if save and path is not None:
            self.settings["config"] = path.name
            save_settings(self.settings)
        self.snap = None
        self.last_error = None
        if path is None:
            self.fields["Token"].set("-")
            return
        source = token_source(path)
        self.fields["Token"].set(f"Set (from {source})" if source else "Missing")

    def open_config(self):
        path = self.config_path()
        if path is None:
            messagebox.showinfo("Proxy Chat", "There's no config yet. Copy config.example.toml to config.toml "
                                "in the Proxy Chat folder and fill it in.")
            return
        subprocess.Popen(["notepad.exe", str(path)])

    # ---- start and stop -----------------------------------------------------

    def toggle(self):
        if self.runner is not None and self.runner.running:
            self.runner.stop()
            self.start_btn.configure(state="disabled", text="Stopping...")
            return
        try:
            self.runner = self.make_runner()
        except StartError as e:
            self.last_error = str(e)
            self.update_view()
            return
        self.last_error = None
        self.snap = None
        self.runner.start()
        self.update_view()

    def make_runner(self):
        """What Start starts. Raises StartError if it can't."""
        path = self.config_path()
        if path is None:
            raise StartError("no config*.toml in the Proxy Chat folder. Copy config.example.toml to config.toml.")
        cfg = load_config(path)
        self.fields["Token"].set(f"Set (from {token_source(path)})" if cfg.token else "Missing")
        if self.dry_var.get():
            return DryRunner(cfg)
        problems = startup_problems(cfg, path)
        if problems:
            raise StartError("; ".join(problems))
        log.info("Starting the bot with %s", path.name)
        return BotRunner(cfg)

    def can_start(self):
        return self.config_path() is not None

    def lock_choices(self, running):
        """What to start can't change while it's running."""
        self.config_box.configure(state="disabled" if running else "readonly")
        self.dry_check.configure(state="disabled" if running else "normal")

    def restart(self):
        """Stop the bot, then start it again (re-reading the config) once it has stopped."""
        if not self.running or self._restarting:
            return
        log.info("Restarting the %s", self.WHAT)
        self._restarting = True
        self.runner.stop()
        self.start_btn.configure(state="disabled", text="Stopping...")
        self.update_view()

    @property
    def running(self):
        return self.runner is not None and self.runner.running

    def on_close(self):
        if self.running:
            if not messagebox.askyesno("Proxy Chat", f"Stop the {self.WHAT} and close?"):
                return
            self.runner.stop()
            self._close_when_stopped(time.monotonic() + 10)
        else:
            self.root.destroy()

    def _close_when_stopped(self, deadline):
        if self.running and time.monotonic() < deadline:
            self.root.after(100, lambda: self._close_when_stopped(deadline))
        else:
            self.root.destroy()

    # ---- admin actions ---------------------------------------------------------

    def _bot(self):
        return self.runner.bot if isinstance(self.runner, BotRunner) and self.running else None

    def _slot(self):
        """The slot the buttons act on. None: the bot's only one."""
        return None

    def resync(self):
        bot = self._bot()
        if bot is not None:
            self.runner.loop.call_soon_threadsafe(bot.resync, self._slot())
            log.info("Resync queued")

    def end_session(self):
        if self._bot() is None or self.snap is None:
            return
        from .bot import session_end_preview, session_end_result
        dialog = tk.Toplevel(self.root)
        dialog.title("End session")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        clear = tk.BooleanVar(value=False)
        text = tk.StringVar()
        key = self.snap.game_key

        def update(*_):
            text.set(session_end_preview(key, clear.get()).replace("`", ""))
        update()
        ttk.Label(dialog, textvariable=text, wraplength=420, justify="left", padding=12).pack(fill="x")
        ttk.Checkbutton(dialog, text="Also clear claims", variable=clear, command=update).pack(
            anchor="w", padx=12)
        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(fill="x")

        def confirm():
            want_clear = clear.get()
            dialog.destroy()

            async def go(bot):
                to_remove, cleared = await bot.end_session(want_clear, self._slot())
                return session_end_result(to_remove, cleared, want_clear)
            self._run_action("End session", go)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right")
        ttk.Button(buttons, text="Confirm", command=confirm).pack(side="right", padx=6)
        dialog.grab_set()

    def start_session(self):
        if self._bot() is None:
            return
        if not messagebox.askyesno("Start session", "Remake every voice channel from the claims now?"):
            return
        from .bot import session_start_result

        async def go(bot):
            slot = self._slot()
            count = await bot.start_session(slot)
            if count is None:
                return ("The session couldn't start: the bot can't act in this server right now. "
                        "Check the Activity tab.")
            return session_start_result(count, bot._slot(slot).store.current)
        self._run_action("Start session", go)

    def toggle_announcement(self):
        if self._bot() is None or self.snap is None:
            return
        from .bot import announcement_end_result, announcement_start_result
        if self.snap.announcement:
            async def go(bot):
                return announcement_end_result(await bot.end_announcement(self._slot()))
            self._run_action("End announcement", go)
            return
        if not messagebox.askyesno(
                "Announcement",
                "Pull every claimed player into the Galactic Community voice channel, whatever their "
                "comms or membership? Players not in voice get a DM with a link. Press End announcement "
                "afterwards to send everyone back where they were."):
            return

        async def go(bot):
            return announcement_start_result(await bot.start_announcement(self._slot()))
        self._run_action("Announcement", go)

    def _run_action(self, title, make):
        bot = self._bot()
        future = self.runner.submit(make(bot)) if bot is not None else None
        if future is not None:
            self._action = (future, title)
            self.update_view()

    def _check_action(self):
        if self._action is None or not self._action[0].done():
            return
        future, title = self._action
        self._action = None
        try:
            messagebox.showinfo(title, future.result().replace("`", ""))
        except Exception as e:
            log.exception("%s failed", title)
            messagebox.showerror(title, f"{title} failed: {e}")

    # ---- refreshing -----------------------------------------------------------

    def tick(self):
        try:
            self._check_action()
            if self.runner is not None:
                if self._snap_future is not None and self._snap_future.done():
                    try:
                        self.snap = self._snap_future.result()
                    except Exception:
                        log.exception("Couldn't read the bot's status")
                    self._snap_future = None
                if self._snap_future is None and self.running:
                    self._snap_future = self.runner.snapshot()
                if self._restarting and not self.running:
                    self._restarting = False
                    self._snap_future = None
                    self.toggle()
                elif not self.running and self.runner.error:
                    self.last_error = self.runner.error
            self.update_view()
        finally:
            self.root.after(SNAPSHOT_MS, self.tick)

    def update_view(self):
        running = self.running
        colour, text = self.banner_text(running, self.snap if running else None)
        bg, fg = COLOURS[colour]
        self.banner.configure(text=text, bg=bg, fg=fg)

        stopping = self.start_btn.cget("text") == "Stopping..."
        if running and not stopping:
            self.start_btn.configure(text=f"Stop {self.WHAT}", state="normal")
        elif not running:
            self.start_btn.configure(text=f"Start {self.WHAT}", state="normal" if self.can_start() else "disabled")
        self.restart_btn.configure(
            text="Restarting..." if self._restarting else f"Restart {self.WHAT}",
            state="normal" if running and not stopping and not self._restarting else "disabled")
        self.lock_choices(running)

        snap = self.snap if running else None
        live = (snap is not None and not snap.dry_run and snap.connected and bool(snap.guild_name)
                and self._action is None)
        self.resync_btn.configure(state="normal" if live else "disabled")
        self.end_btn.configure(state="normal" if live and snap.game_key and not snap.paused else "disabled")
        self.start_session_btn.configure(state="normal" if live and snap.game_key and snap.paused else "disabled")
        self.announce_btn.configure(
            text="End announcement" if snap is not None and snap.announcement else "Announcement",
            state="normal" if live and snap.game_key and not snap.paused else "disabled")
        self.fill_overview(snap)
        self.fill_tables(snap)

    def banner_text(self, running, snap):
        return status.banner(running, snap, self.last_error)

    def fill_overview(self, snap):
        f = self.fields
        if snap is None or snap.dry_run:
            for name in ("Logged in as", "Server", "Category", "Commands channel", "Announcements", "Permissions"):
                f[name].set("(dry run)" if snap is not None else "-")
        else:
            f["Logged in as"].set(snap.user or "-")
            f["Server"].set(f"{snap.guild_name} ({snap.guild_id})" if snap.guild_name
                            else f"not in server {snap.guild_id}" if snap.connected else "-")
            f["Category"].set(snap.category or ("not found" if snap.category_missing else "-"))
            f["Commands channel"].set(snap.commands_channel or "none")
            f["Announcements"].set(snap.announce_channel or "off")
            if not snap.permissions_checked:
                f["Permissions"].set("-")
            else:
                notes = []
                if snap.missing_permissions:
                    notes.append("Missing on the category: " + ", ".join(snap.missing_permissions))
                if snap.risky_permissions:
                    notes.append("Has server-wide (only needs them on its category): "
                                 + ", ".join(snap.risky_permissions))
                f["Permissions"].set("\n".join(notes) or "OK, locked to its category")
        if snap is None:
            for name in ("game.log", "Game key", "Last game date", "Last event", "Last monthly sweep", "Session",
                         "Galactic Community", "Player empires"):
                f[name].set("-")
            return
        f["game.log"].set(snap.log_path + ("" if snap.log_exists else "  (not there yet: start Stellaris)"))
        f["Game key"].set(snap.game_key or "no game yet")
        f["Last game date"].set(snap.last_date or "-")
        f["Last event"].set(ago(snap.last_event_at))
        f["Last monthly sweep"].set(snap.last_sweep_date or "none yet (is the mod in everyone's playset?)")
        f["Session"].set("Ended" if snap.paused else "Live")
        f["Galactic Community"].set(snap.galcom if snap.game_key else "-")
        claimed = sum(1 for e in snap.empires if e.claimed_by)
        f["Player empires"].set(f"{len(snap.empires)} ({claimed} claimed)" if snap.game_key else "-")

    def fill_tables(self, snap):
        empires, channels = [], []
        if snap is not None:
            for e in snap.empires:
                embassy = f"{e.embassy} ({e.in_embassy} in it)" if e.embassy else ""
                empires.append(((e.id, e.name, e.ruler, "Player" if e.player else "AI (player dropped)",
                                 ", ".join(e.claimed_by) or "unclaimed", e.quadrant, ", ".join(e.comms) or "none",
                                 e.federation, "✓" if e.council else "", embassy),
                                ("unclaimed",) if not e.claimed_by else ()))
            for c in snap.channels:
                channels.append(((c.name, c.kind, ", ".join(c.occupants), "; ".join(c.hidden_from)), ()))
        self._fill(self.empires, empires)
        self._fill(self.channels, channels)

    def _fill(self, tree, rows):
        column, reverse = self._sort.get(tree, (None, False))
        if column is not None:
            index = list(tree["columns"]).index(column)
            rows = sorted(rows, key=lambda r: _sort_key(r[0][index]), reverse=reverse)
        if self._rows.get(tree) == rows:
            return
        self._rows[tree] = rows
        tree.delete(*tree.get_children())
        for values, tags in rows:
            tree.insert("", "end", values=values, tags=tags)

    def sort_by(self, tree, column):
        current, reverse = self._sort.get(tree, (None, False))
        self._sort[tree] = (column, not reverse if current == column else False)
        self._rows.pop(tree, None)
        self.fill_tables(self.snap if self.running else None)

    # ---- the activity log -----------------------------------------------------

    def drain_log(self):
        try:
            added_error = False
            while True:
                try:
                    level, line = self.log_queue.get_nowait()
                except queue.Empty:
                    break
                self.log_lines.append((level, line))
                if level >= LEVELS[self.level_var.get()]:
                    self._append(level, line)
                added_error |= level >= logging.ERROR
            if added_error and self.tabs.select() != str(self.activity_tab):
                self.tabs.tab(self.activity_tab, text="Activity ⚠")
        finally:
            self.root.after(LOG_MS, self.drain_log)

    def _append(self, level, line):
        tag = "error" if level >= logging.ERROR else "warning" if level >= logging.WARNING else ""
        at_end = self.log_text.yview()[1] >= 0.999
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n", tag)
        excess = int(self.log_text.index("end-1c").split(".")[0]) - LOG_LINES
        if excess > 0:
            self.log_text.delete("1.0", f"{excess + 1}.0")
        self.log_text.configure(state="disabled")
        if at_end:
            self.log_text.see("end")

    def redraw_log(self):
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        minimum = LEVELS[self.level_var.get()]
        for level, line in self.log_lines:
            if level >= minimum:
                self._append(level, line)

    def copy_log(self):
        minimum = LEVELS[self.level_var.get()]
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(line for level, line in self.log_lines if level >= minimum))

    def _tab_changed(self):
        if self.tabs.select() == str(self.activity_tab):
            self.tabs.tab(self.activity_tab, text="Activity")


def _sort_key(value):
    return (0, value, "") if isinstance(value, int) else (1, 0, str(value).casefold())


def main(app=App):
    root = tk.Tk()
    try:
        ttk.Style(root).theme_use("vista")
    except tk.TclError:
        pass
    app(root)
    root.mainloop()
