# Bot GUI: what it shows (plan)

Status: **built**. It's `proxychat_bot/gui.py` and `status.py`, and `start_bot_gui.bat`
starts it. A few details differ from the plan below:

- Errors mark the Activity tab as "Activity ⚠" rather than turning it red, because
  tkinter tabs can't be coloured one at a time.
- The window remembers the last config in `gui_settings.json`, which git ignores.

**Goal:** a basic window for the host running the local bot (`proxychat_bot`) on their
PC, in place of the console window from `start_bot.bat`. It shows at a glance that the bot
is connected, that it's reading the game, and who is where. It's also where the
host starts and stops the bot. The command line and the slash commands stay as they are.

**Out of scope:** the central server and relay (on hold until there's demand).

---

## 1. Ground rules

- **Toolkit: tkinter** (part of the Python standard library), so there's nothing new to install.
- **Same bot, new front end.** The GUI starts the existing `ProxyChatBot` on a background
  thread and reads its state. It has no separate logic, so the GUI and the slash
  commands can't disagree.
- **Read-mostly.** Version 1 shows information plus a few controls: Start/Stop, Resync,
  and Session end/start. Cleanup and claims clear stay in Discord, where they already
  preview first and ask for `confirm:True`.
- **Doesn't touch the token.** It never reads it out, edits it or saves it. It only
  says "set (from config.toml)", "set (from the environment variable)" or "missing".
  Setting the token stays a config or environment variable task.
- **The bot only starts when you press Start.** Opening the window never starts it.
- Started from `start_bot_gui.bat` (with `pythonw`, so there's no console), or
  `python -m proxychat_bot --gui`.

---

## 2. Layout

One window, from top to bottom: a status banner, then the controls, then tabs.

### 2.1 Status banner (always visible, colour-coded)

| State | Colour | Text (draft) |
|---|---|---|
| Stopped | grey | Not running. Press Start. |
| Connecting | blue | Connecting to Discord... |
| Running, no game yet | blue | Connected. Waiting for Stellaris (no Proxy Chat events in game.log yet). |
| Running | green | Running: game *key*, *date*. |
| Session ended | amber | Session ended: channels come back when the game is played again (or `/proxychat session start`). |
| Paused for permissions | red | Paused: the bot's role has *X* server-wide. Untick these on its role in Server Settings. |
| Can't start | red | Can't start: *reason* (config file not found, no token, guild_id not set, bot not in that server, category not found). |
| Disconnected | amber | Lost connection to Discord. Reconnecting... |

### 2.2 Controls

- **Config**: a drop-down of the `config*.toml` files in the project folder (for example
  `config.toml` for the test server and `config.stellaris-server.toml`), so one
  window replaces both `.bat` files. It can only be changed while the bot is stopped.
- **Start bot / Stop bot** (one button). The window opens with the bot stopped, and it
  remembers the last config chosen.
- **Dry run** checkbox (only while stopped). It watches game.log without touching Discord,
  as `--dry-run` does.
- **Resync now**: does the same as `/proxychat resync`. It's safe and only rebuilds
  channels from the current state.
- **End session...**: does the same as `/proxychat session end`. It first shows the
  same summary the slash command gives (for game *key*, its *N* voice channels are
  removed, each now or once it's empty, and claims are kept or cleared). It also has an
  **Also clear claims** checkbox (`clear_claims:True`), then **Confirm** or **Cancel**.
  Afterwards it reports the result ("*N* channel(s) will be removed", plus the number of
  claims cleared). Only available while the bot is running and a session is live.
- **Start session**: does the same as `/proxychat session start`. It asks "Remake every
  voice channel from the claims now?" before going ahead, then reports "*N* voice
  channel(s) ready for *M* claim(s)". Only available while the bot is running, a game is
  tracked and the session has ended.

### 2.3 Tab: Overview

**Discord**

| Item | Source |
|---|---|
| Logged in as | `bot.user` |
| Server | Guild name (and id) from `guild_id` |
| Category | Its name, and whether it was found or created |
| Commands channel | `#bot-commands`, or "none" |
| Announcements | The channel name, or "off" |
| Permissions | "OK, locked to its category", or the list of missing or extra permissions (from `check_permissions`) |
| Token | Set / missing, and where it comes from (never the value) |

**Game**

| Item | Source | Why |
|---|---|---|
| game.log | Path, and whether it exists | The most common setup mistake |
| Game key | `store.current.key` | Which campaign is live |
| Last game date | `game.last_date` | Shows the mod is writing to the log |
| Last event | Wall-clock time of the last event, e.g. "4 s ago" | Shows if the game is paused or closed |
| Last monthly sweep | Game date of the last `SWEEP_END` | If it never shows up, the mod is probably missing from someone's playset |
| Session | Live / ended | `store.paused` |
| Galactic Community | Not formed / formed / **Senate in session** | `galcom_formed`, `galcom_session` |

### 2.4 Tab: Empires

A table with one row per player empire in the current game. It's the same information as
`/proxychat status`, but sortable and without the 2000-character limit.

| Column | Source |
|---|---|
| Id | `country.id` |
| Empire | `country.name` |
| Ruler | `country.ruler` |
| Controlled by | Player or AI (dropped player) |
| Claimed by | Each player's display name as it appears in the server (their server nickname if they have one, else their global display name). Never raw ids. Anyone who left the server shows as "(left the server)". |
| Quadrant | NE / NW / SE / SW, or blank |
| Comms with | Names of the empires it has contact with |
| Federation | Member of / associate of |
| Council | ✓ if on the Galactic Council |
| Embassy | The channel name, plus how many people are in it now |

Unclaimed empires are highlighted, so the host can nudge people to `/claim`.

### 2.5 Tab: Voice channels

The bot's channels right now, in the order Discord shows them:

| Column | Notes |
|---|---|
| Channel | Galactic Community, Council, quadrants, federations, embassies, calls |
| Type | Embassy / federation / room / call |
| In it now | Server display names (as above) |
| Hidden from | For embassies hidden by the occupancy rule: who can't see it, and why ("X is inside, and you have no comms with X") |

This is the main thing the console can't show today. It answers "why can't I see B's
channel?" without anyone digging through logs.

### 2.6 Tab: Activity

- The bot's log lines as they happen (comms established, channels created or deleted,
  join requests, people moved or disconnected, warnings and errors), with timestamps.
- A **level filter** (Info / Warnings / Errors) and a **Copy** button.
- It keeps the last ~1000 lines. Errors also turn a small marker on the tab red, until you
  open the tab.

---

## 3. Closing the window

If the bot is running, the window asks "Stop the bot?" and stops it cleanly. State is
already saved in `state.json` as it goes, so nothing is lost. There's no system tray in
version 1, because tkinter doesn't support one.

---

## 4. Deliberately left out of version 1

- Cleanup and claims clear: they stay as slash commands, which already preview first.
- Assigning or unassigning claims from the GUI.
- Anything to do with the token.
- A first-run wizard for the config. For now, a **Open config.toml** button opens the file
  in Notepad, and the banner says what's missing.
- Charts and history: it only shows the current state.

---

## 5. Code changes this needs (summary, not final)

1. The bot exposes a read-only **snapshot** of its state for the GUI: connection, guild,
   category, permission findings, current game, channels and occupants. This is built
   on the bot's own event loop (`asyncio.run_coroutine_threadsafe`), so the GUI never
   touches discord.py objects from its own thread.
2. A `logging.Handler` that forwards log records to the GUI's activity tab through a queue.
3. Start and stop: the bot runs with `bot.start()` on a worker thread's event loop, and
   stops with `bot.close()`.
4. Session end and start: the buttons call the bot's existing `end_session()` (preview first,
   then the real run) and `start_session()`, on the bot's event loop. They don't copy the
   slash commands' logic.
5. Display names come from the guild's members (`member.display_name`, which is the server
   nickname if one is set). The bot has no privileged intents, so it fetches members it
   doesn't have cached by id, and caches them for the window.
6. A new `proxychat_bot/gui.py`, a `--gui` flag and `start_bot_gui.bat`.
7. Tests for the snapshot and the session actions. The GUI itself stays thin.

---

## 6. Decisions (from review)

1. The bot starts only when you press **Start bot**, never automatically.
2. The GUI doesn't touch the token.
3. **End session** and **Start session** are buttons, with a preview and confirmation.
4. Players are shown by their display name as it appears in the server.
