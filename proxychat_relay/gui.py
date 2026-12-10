"""The client's window: reads Stellaris's game.log on this PC and sends the mod's events to the central server.

  python -m proxychat_relay gui        (start_client.bat)

The relay (relay.py) with a window on it. The server is reached by IP address over
a private network (ZeroTier), which encrypts the connection, so plain http is
allowed here, but only to private addresses (client.check_url). Every request is
still signed with this PC's key, as always.

Only needs the relay's own packages (requirements/relay.txt): no Discord, no token.
"""

import logging
import queue
import socket
import threading
import time
import tkinter as tk
import urllib.parse
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from proxychat_core.names import clean_name

from . import config as relay_config
from .client import Client, RelayError, Revoked, UpdateNeeded, check_url
from .relay import Relay

log = logging.getLogger("proxychat.client")

PORT = 18080                  # the server window's default
LOG_LINES = 1000
TICK_MS = 500
TEST_SECONDS = 5
# (background, text) for the banner
GREY, BLUE, GREEN, AMBER, RED = (("#e3e3e3", "#333333"), ("#dce9f7", "#0b3d6e"), ("#dcefdc", "#1d5b1d"),
                                 ("#fbecc8", "#6b4a00"), ("#f7d9d9", "#7a1212"))


# ---- the server's address -----------------------------------------------------------

def server_url(host, port):
    """The server's URL from what's typed in the Host IP and Port boxes, or RelayError."""
    host, port = host.strip(), str(port).strip()
    if not host:
        raise RelayError("Enter the server PC's ZeroTier IP address.")
    if "://" in host:
        return check_url(host, allow_insecure_local=True, allow_private=True)
    if host.count(":") == 1:          # typed as 10.1.2.3:18080
        host, port = host.split(":")
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise RelayError(f"The port must be a number (normally {PORT}).")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"            # IPv6
    return check_url(f"http://{host}:{port}", allow_insecure_local=True, allow_private=True)


def split_url(url):
    """(host, port) to show in the boxes for a saved server URL."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "http":
        return url, str(PORT)
    return parts.hostname or "", str(parts.port or 80)


def make_client(url, key_id=None, key=None):
    return Client(url, key_id, key, allow_insecure_local=True, allow_private=True)


def check_connection(url, seconds=TEST_SECONDS):
    """(whether anything answers at the server's address, what to tell the person)."""
    parts = urllib.parse.urlsplit(url)
    host, port = parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    try:
        socket.create_connection((host, port), seconds).close()
    except ConnectionRefusedError:
        return False, (f"{host} is there, but nothing is listening on port {port}. "
                       "Has the server been started in its window?")
    except OSError:
        return False, (f"No answer from {host} port {port}. Check that ZeroTier is connected on both PCs, that "
                       "they're on the same ZeroTier network, that the server has been started, and that the "
                       f"server PC's firewall allows port {port}.")
    return True, f"The server at {host} port {port} is answering."


# ---- running the relay off the window's thread ----------------------------------------

class Runner:
    def __init__(self, cfg, client):
        self.cfg = cfg
        self.relay = Relay(cfg, client, say=log.info)
        self.error = None
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._main, name="proxychat-relay", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self._stop.set()

    @property
    def running(self):
        return self.thread.is_alive()

    @property
    def stopping(self):
        return self._stop.is_set()

    def _main(self):
        log.info("Reading %s", self.cfg.log_path)
        try:
            while not self._stop.is_set():
                self.relay.step()
                self._stop.wait(self.cfg.poll_seconds)
        except (Revoked, UpdateNeeded) as e:
            log.error("%s", e)
            self.error = str(e)
        except Exception as e:
            log.exception("The client stopped with an error")
            self.error = f"Stopped with an error: {e}"
        finally:
            self.relay.stop()


def banner(relay, cfg, has_key, error=None):
    """(colours, text) for the status banner. relay: None when it isn't running."""
    if relay is None:
        if error:
            return RED, error
        if cfg is None or not has_key:
            return GREY, "Not paired yet. Enter the host's IP, your name and a pairing code, then press Pair."
        return GREY, "Not running. Press Start sending."
    if relay.problem:
        return AMBER, f"{relay.problem.rstrip('.')}. Retrying..."
    if relay.lease == "denied":
        return AMBER, "Another client is sending this game right now. Waiting for it to stop."
    if relay.lease is None:
        return BLUE, "Connecting to the server..."
    if not cfg.log_path.exists():
        return BLUE, "Connected. There's no game.log yet: start Stellaris."
    if relay.seq == 0:
        return BLUE, "Connected. Waiting for Proxy Chat events in game.log (is the mod in the playset?)."
    return GREEN, f"Sending game events to {cfg.slot or 'the server'}."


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


# ---- the window ------------------------------------------------------------------------

class ClientApp:
    def __init__(self, root, config_path, store):
        self.root = root
        self.config_path = Path(config_path)
        self.store = store
        self.runner = None
        self.error = None
        self.busy = None               # what a background job (pairing, testing) is doing
        self.done = queue.Queue()      # (what to do with it, result or exception), for the window's thread
        self.log_queue = queue.Queue()
        self.load()

        logging.getLogger().addHandler(QueueHandler(self.log_queue))
        logging.getLogger().setLevel(logging.INFO)

        root.title("Proxy Chat client")
        root.geometry("720x520")
        root.minsize(600, 420)
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._build()
        self.tick()

    def load(self):
        try:
            self.cfg = relay_config.load(self.config_path)
        except (KeyError, ValueError, OSError):
            self.cfg = None
            self.error = f"{self.config_path} can't be read. Pair again."
        self.key = self.store.get(self.cfg.key_id) if self.cfg is not None else None

    def _build(self):
        self.banner = tk.Label(self.root, anchor="w", justify="left", padx=12, pady=8, wraplength=690,
                               font=("Segoe UI", 11, "bold"))
        self.banner.pack(fill="x")
        form = ttk.Frame(self.root, padding=(10, 8))
        form.pack(fill="x")
        form.columnconfigure(1, weight=1)

        host, port = split_url(self.cfg.server_url) if self.cfg is not None else ("", str(PORT))
        self.host_var = tk.StringVar(value=host)
        self.port_var = tk.StringVar(value=port)
        self.name_var = tk.StringVar(value=self.cfg.label if self.cfg is not None else "")
        self.code_var = tk.StringVar()
        self.log_var = tk.StringVar(value=str(self.cfg.log_path if self.cfg is not None else relay_config.DEFAULT_LOG))

        def row(i, label, *widgets):
            ttk.Label(form, text=label).grid(row=i, column=0, sticky="w", padx=(0, 8), pady=3)
            for column, widget in enumerate(widgets, 1):
                widget.grid(row=i, column=column, sticky="ew", padx=(0, 6), pady=3)

        address = ttk.Frame(form)
        host_box = ttk.Entry(address, textvariable=self.host_var, width=24)
        host_box.pack(side="left")
        ttk.Label(address, text="Port:").pack(side="left", padx=(12, 4))
        port_box = ttk.Entry(address, textvariable=self.port_var, width=8)
        port_box.pack(side="left")
        self.test_btn = ttk.Button(form, text="Test connection", command=self.test)
        row(0, "Host IP (ZeroTier):", address, self.test_btn)
        name_box = ttk.Entry(form, textvariable=self.name_var)
        row(1, "Your name:", name_box)
        code_box = ttk.Entry(form, textvariable=self.code_var)
        self.pair_btn = ttk.Button(form, text="Pair", command=self.pair)
        row(2, "Pairing code:", code_box, self.pair_btn)
        log_box = ttk.Entry(form, textvariable=self.log_var)
        self.browse_btn = ttk.Button(form, text="Browse...", command=self.browse)
        row(3, "game.log:", log_box, self.browse_btn)
        # Can't be changed while it's running
        self.inputs = [host_box, port_box, name_box, code_box, log_box, self.test_btn, self.pair_btn, self.browse_btn]

        bar = ttk.Frame(self.root, padding=(10, 0, 10, 6))
        bar.pack(fill="x")
        self.start_btn = ttk.Button(bar, text="Start sending", command=self.toggle)
        self.start_btn.pack(side="left")
        self.stats_var = tk.StringVar()
        ttk.Label(bar, textvariable=self.stats_var, foreground="#555").pack(side="left", padx=12)

        frame = ttk.Frame(self.root, padding=(10, 0, 10, 10))
        frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(frame, wrap="word", state="disabled", font=("Consolas", 9), height=8)
        scroll = ttk.Scrollbar(frame, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)
        self.log_text.tag_configure("warning", foreground="#8a5a00")
        self.log_text.tag_configure("error", foreground="#b00020")

    # ---- background jobs ----

    def job(self, what, work, finished):
        """Run work() off the window's thread, then finished(result or exception) back on it."""
        if self.busy:
            return
        self.busy = what

        def run():
            try:
                result = work()
            except Exception as e:
                result = e
            self.done.put((finished, result))
        threading.Thread(target=run, daemon=True).start()
        self.update_view()

    def _url(self):
        """The typed server address, or None (after saying what's wrong with it)."""
        try:
            return server_url(self.host_var.get(), self.port_var.get())
        except (RelayError, ValueError) as e:
            messagebox.showwarning("Proxy Chat", str(e))
            return None

    def test(self):
        url = self._url()
        if url is None:
            return

        def finished(result):
            ok, text = result if isinstance(result, tuple) else (False, str(result))
            log.log(logging.INFO if ok else logging.WARNING, "%s", text)
            (messagebox.showinfo if ok else messagebox.showwarning)("Test connection", text)
        self.job("Testing the connection...", lambda: check_connection(url), finished)

    def pair(self):
        from .__main__ import pair
        url = self._url()
        if url is None:
            return
        name = clean_name(self.name_var.get(), "", 32)
        code = self.code_var.get().strip()
        if not name or not code:
            messagebox.showwarning("Proxy Chat", "Enter your name, and the pairing code from the server's window.")
            return
        log_path = self.log_var.get().strip()

        def finished(result):
            if isinstance(result, Exception):
                self.error = f"Pairing failed: {result}"
                log.error("%s", self.error)
                return
            self.error = None
            self.code_var.set("")
            self.load()
            log.info("Paired as %s for %s. Press Start sending.", self.cfg.label, self.cfg.slot)
        self.job("Pairing...", lambda: pair(make_client(url), code, name, log_path, self.config_path, self.store),
                 finished)

    def browse(self):
        path = filedialog.askopenfilename(title="Stellaris's game.log", filetypes=[("game.log", "*.log")],
                                          initialdir=Path(self.log_var.get()).parent)
        if path:
            self.log_var.set(str(Path(path)))

    # ---- start and stop ----

    @property
    def running(self):
        return self.runner is not None and self.runner.running

    @property
    def paired(self):
        return self.cfg is not None and self.key is not None

    def toggle(self):
        if self.running:
            self.runner.stop()
            self.update_view()
            return
        url = self._url()
        if url is None or not self.paired:
            return
        # The server's address or the log's path can change without pairing again
        self.cfg.server_url = url
        self.cfg.log_path = Path(self.log_var.get().strip() or relay_config.DEFAULT_LOG)
        try:
            relay_config.save(self.cfg, self.config_path)
            self.runner = Runner(self.cfg, make_client(url, self.cfg.key_id, self.key))
        except (RelayError, OSError) as e:
            self.error = str(e)
            return
        self.error = None
        self.runner.start()
        self.update_view()

    def on_close(self):
        if self.running:
            if not messagebox.askyesno("Proxy Chat", "Stop sending and close?"):
                return
            self.runner.stop()
            self._close_when_stopped(time.monotonic() + 20)
        else:
            self.root.destroy()

    def _close_when_stopped(self, deadline):
        if self.running and time.monotonic() < deadline:
            self.root.after(100, lambda: self._close_when_stopped(deadline))
        else:
            self.root.destroy()

    # ---- refreshing ----

    def tick(self):
        try:
            while not self.done.empty():
                finished, result = self.done.get()
                self.busy = None
                finished(result)
            if self.runner is not None and not self.runner.running:
                self.error = self.runner.error
                self.runner = None
            self.drain_log()
            self.update_view()
        finally:
            self.root.after(TICK_MS, self.tick)

    def update_view(self):
        running, idle = self.running, not self.running and not self.busy
        relay = self.runner.relay if running else None
        colours, text = (BLUE, self.busy) if self.busy else banner(relay, self.cfg, self.key is not None, self.error)
        self.banner.configure(text=text, bg=colours[0], fg=colours[1])
        for widget in self.inputs:
            widget.configure(state="normal" if idle else "disabled")
        if running:
            stopping = self.runner.stopping
            self.start_btn.configure(text="Stopping..." if stopping else "Stop sending",
                                     state="disabled" if stopping else "normal")
            self.stats_var.set(f"{relay.sent} events sent, {len(relay.pending)} waiting")
        else:
            self.start_btn.configure(text="Start sending", state="normal" if idle and self.paired else "disabled")
            self.stats_var.set(f"Paired as {self.cfg.label} for {self.cfg.slot}" if self.paired else "")

    def drain_log(self):
        while True:
            try:
                level, line = self.log_queue.get_nowait()
            except queue.Empty:
                return
            tag = "error" if level >= logging.ERROR else "warning" if level >= logging.WARNING else ""
            self.log_text.configure(state="normal")
            self.log_text.insert("end", line + "\n", tag)
            excess = int(self.log_text.index("end-1c").split(".")[0]) - LOG_LINES
            if excess > 0:
                self.log_text.delete("1.0", f"{excess + 1}.0")
            self.log_text.configure(state="disabled")
            self.log_text.see("end")


def main(config_path, store):
    root = tk.Tk()
    try:
        ttk.Style(root).theme_use("vista")
    except tk.TclError:
        pass
    ClientApp(root, config_path, store)
    root.mainloop()
    return 0
