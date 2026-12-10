"""Read-only snapshots of what the bot knows, for the host's window (gui.py).

A snapshot is plain data: building one never changes the bot, its state or Discord.
bot_snapshot must run on the bot's own event loop (the GUI uses
asyncio.run_coroutine_threadsafe), so discord.py objects are never touched from
the GUI's thread. Players are named as they appear in the server: their server
nickname if they have one, else their display name.
"""

from dataclasses import dataclass, field

import discord

from proxychat_core.names import clean_name
from proxychat_core.state import COUNCIL_CHANNEL, GALCOM_CHANNEL, QUADRANT_CHANNELS, QUADRANTS

from .embassy import _compatible, desired_embassies, resolve_occupancy

LEFT = "(left the server)"

KIND_EMBASSY, KIND_ROOM, KIND_FEDERATION, KIND_CALL, KIND_LEAVING = (
    "Embassy", "Room", "Federation", "Call", "Being removed")


@dataclass
class EmpireRow:
    id: int
    name: str
    ruler: str
    player: bool                 # False: the player dropped and the AI runs it
    claimed_by: list[str]
    quadrant: str
    comms: list[str]
    federation: str
    council: bool
    embassy: str                 # the embassy channel's name, "" when it has none
    in_embassy: int | None       # how many people are in it now (None: no channel)


@dataclass
class ChannelRow:
    name: str
    kind: str
    occupants: list[str]
    hidden_from: list[str]       # "Name (no comms with Empire)", for embassies under the occupancy rule


@dataclass
class Snapshot:
    dry_run: bool = False
    # Discord (blank in a dry run)
    connected: bool = False
    reconnecting: bool = False   # was connected, and lost it
    user: str = ""
    guild_id: int = 0
    guild_name: str = ""         # "" when the bot isn't in that server (or not connected yet)
    category: str = ""
    category_missing: bool = False
    commands_channel: str = ""
    announce_channel: str = ""
    risky_permissions: list[str] = field(default_factory=list)
    missing_permissions: list[str] = field(default_factory=list)
    permissions_checked: bool = False
    refused: str | None = None
    # Game
    log_path: str = ""
    log_exists: bool = False
    game_key: str | None = None
    last_date: str | None = None
    last_event_at: float | None = None
    last_sweep_date: str | None = None
    paused: bool = False
    galcom: str = "Not formed"
    announcement: bool = False   # everyone is called into the Galactic Community channel
    empires: list[EmpireRow] = field(default_factory=list)
    channels: list[ChannelRow] = field(default_factory=list)


def label(game, country_id):
    c = game.countries.get(country_id)
    return clean_name(c.name if c else "", f"Empire {country_id}")


def display_name(member):
    return LEFT if member is None else clean_name(getattr(member, "display_name", ""), f"user {member.id}")


def _galcom(game):
    if game.announcement:
        return "Announcement: every player called in"
    if not game.galcom_formed:
        return "Not formed"
    return "Formed, Senate in session" if game.galcom_session else "Formed, Senate not in session"


def _federation(game, cid):
    parts = []
    for fed in sorted(game.federations.values(), key=lambda f: f.name.casefold()):
        fname = clean_name(fed.name, f"Federation {fed.id}")
        if cid in fed.members:
            parts.append(fname)
        elif cid in fed.associates:
            parts.append(f"{fname} (associate)")
    return ", ".join(parts)


def empire_rows(game, names, embassies=None):
    """One row per player empire. names: user id -> display name. embassies:
    country id -> (channel name, people in it), for the ones with a channel."""
    embassies = embassies or {}
    rows = []
    for cid in sorted(game.countries):
        c = game.countries[cid]
        emb_name, emb_count = embassies.get(cid, ("", None))
        rows.append(EmpireRow(
            id=cid,
            name=label(game, cid),
            ruler=clean_name(c.ruler),
            player=c.human,
            claimed_by=sorted((names.get(u, LEFT) for u in game.claimers(cid)), key=str.casefold),
            quadrant=QUADRANTS.get(game.quadrants.get(cid), ""),
            comms=sorted((label(game, o) for o in game.contacts(cid)), key=str.casefold),
            federation=_federation(game, cid),
            council=cid in game.council,
            embassy=emb_name,
            in_embassy=emb_count,
        ))
    return rows


def _fill_game(snap, store, log_path, last_event_at, last_sweep_date):
    if log_path is not None:   # None on the central server: the relays read the logs
        snap.log_path = str(log_path)
        snap.log_exists = log_path.exists()
    snap.last_event_at = last_event_at
    snap.last_sweep_date = last_sweep_date
    snap.paused = store.paused
    game = store.current
    if game is not None:
        snap.game_key = game.key
        snap.last_date = game.last_date
        snap.galcom = _galcom(game)
        snap.announcement = game.announcement
    return game


def offline_snapshot(store, log_path, last_event_at=None, last_sweep_date=None):
    """A dry run's snapshot: the game as read from game.log, with no Discord at all."""
    snap = Snapshot(dry_run=True)
    game = _fill_game(snap, store, log_path, last_event_at, last_sweep_date)
    if game is not None:
        snap.empires = empire_rows(game, {})
    return snap


def _room_kind(key):
    if key > 0:
        return KIND_EMBASSY
    if key in (GALCOM_CHANNEL, COUNCIL_CHANNEL) or key in QUADRANT_CHANNELS.values():
        return KIND_ROOM
    return KIND_LEAVING


async def bot_snapshot(bot, slot=None):
    """The running bot's snapshot. Run it on the bot's event loop."""
    slot = bot._slot(slot)
    settings = slot.settings
    snap = Snapshot(connected=bot.connected and bot.is_ready(), guild_id=settings.guild_id,
                    category_missing=slot.category_missing, refused=slot.refused)
    snap.reconnecting = bot.ever_connected and not snap.connected
    if bot.user is not None:
        snap.user = str(bot.user)
    game = _fill_game(snap, slot.store, getattr(bot.cfg, "log_path", None), slot.last_event_at, slot.last_sweep_date)
    if slot.permission_notes is not None:
        snap.permissions_checked = True
        snap.risky_permissions, snap.missing_permissions = map(list, slot.permission_notes)

    guild = bot.get_guild(settings.guild_id) if bot.is_ready() else None
    if guild is None:
        if game is not None:
            snap.empires = empire_rows(game, {})
        return snap
    snap.guild_name = clean_name(getattr(guild, "name", ""), f"Server {guild.id}")
    category = guild.get_channel(slot.category_id) if slot.category_id else None
    if category is not None:
        snap.category = clean_name(category.name, "Category")
    commands = guild.get_channel(slot.store.commands_channel) if slot.store.commands_channel else None
    snap.commands_channel = f"#{commands.name}" if commands is not None else ""
    announce = guild.get_channel(settings.announce_channel_id) if settings.announce_channel_id else None
    snap.announce_channel = f"#{announce.name}" if announce is not None else ""
    if game is None:
        return snap

    names = {u: display_name(await bot.member(guild, u)) for u in game.claims}

    # The slot's voice channels, in Discord's order
    voice = []
    if category is not None:
        voice = sorted((c for c in category.channels
                        if c.type == discord.ChannelType.voice and bot.ours(c, slot)),
                       key=lambda c: (c.position, c.id))
    by_channel = {ch: key for key, ch in game.channels.items()}
    feds = {ch: fid for fid, ch in game.fed_channels.items()}
    wanted = {} if slot.store.paused else desired_embassies(game)

    embassies = {}
    for channel in voice:
        present = bot.occupants(guild, channel)
        occupants = [display_name(m) for m in present]
        hidden = []
        if channel.id in slot.calls:
            kind = KIND_CALL
        elif channel.id in feds:
            kind = KIND_FEDERATION if not slot.store.paused else KIND_LEAVING
        elif channel.id in by_channel:
            key = by_channel[channel.id]
            kind = _room_kind(key) if not slot.store.paused else KIND_LEAVING
            if kind == KIND_EMBASSY:
                embassies[key] = (channel.name, len(present))
                emb = wanted.get(key)
                if emb is None:
                    kind = KIND_LEAVING
                else:
                    hidden = _hidden_from(game, emb, present, names)
        else:
            kind = KIND_LEAVING
        snap.channels.append(ChannelRow(channel.name, kind, occupants, hidden))

    snap.empires = empire_rows(game, names, embassies)
    return snap


def _hidden_from(game, emb, present, names):
    """Who the occupancy rule hides this embassy from right now, and because of whom."""
    allowed, _ = resolve_occupancy(game, emb, [m.id for m in present])
    inside = [game.claims[m.id] for m in present if m.id in game.claims]
    result = []
    for user in sorted(emb.allowed_users - allowed, key=lambda u: names.get(u, LEFT).casefold()):
        mine = game.claims.get(user)
        blockers = sorted({label(game, c) for c in inside if not _compatible(game, mine, c)}, key=str.casefold)
        why = f" (no comms with {', '.join(blockers)})" if blockers else ""
        result.append(f"{names.get(user, LEFT)}{why}")
    return result


# ---- the status banner ----------------------------------------------------

GREY, BLUE, GREEN, AMBER, RED = "grey", "blue", "green", "amber", "red"


def banner(running, snap, error=None):
    """(colour, text) for the window's status banner.

    running: the bot (or dry run) has been started and not stopped. error: why it
    couldn't start or stopped by itself. snap: the latest Snapshot, or None.
    """
    if not running:
        if error:
            return RED, f"Can't start: {error}"
        return GREY, "Not running. Press Start bot."
    if snap is None:
        return BLUE, "Starting..."
    if snap.dry_run:
        if snap.game_key is None:
            return BLUE, "Dry run (not connected to Discord): waiting for Proxy Chat events in game.log."
        return GREEN, f"Dry run (not connected to Discord): game {snap.game_key}, {snap.last_date or '?'}."
    if snap.reconnecting:
        return AMBER, "Lost connection to Discord. Reconnecting..."
    if not snap.connected:
        return BLUE, "Connecting to Discord..."
    if snap.refused:
        return RED, (f"Paused: the bot's role has {snap.refused} server-wide. "
                     "Untick these on its role in Server Settings.")
    if not snap.guild_name:
        return RED, (f"The bot isn't in server {snap.guild_id}. Invite it, or check guild_id in the config.")
    if snap.category_missing:
        return RED, "The category set by category_id can't be found. Check category_id, and that the bot can see it."
    if snap.missing_permissions:
        return RED, (f"Missing on the category: {', '.join(snap.missing_permissions)}. "
                     "Add them for the bot's role in the category's permissions.")
    if snap.paused:
        return AMBER, ("Session ended: channels come back when the game is played again "
                       "(or press Start session).")
    if snap.game_key is None:
        return BLUE, "Connected. Waiting for Stellaris (no Proxy Chat events in game.log yet)."
    return GREEN, f"Running: game {snap.game_key}, {snap.last_date or '?'}."
