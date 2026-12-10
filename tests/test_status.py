"""The host window's view of the bot (status.py) and the hooks it uses on the bot."""

import asyncio
import time

import pytest

from proxychat_bot import status
from proxychat_bot.bot import session_end_preview, session_end_result, session_start_result
from proxychat_bot.config import config_files, load_config, startup_problems, token_source
from proxychat_core.protocol import CountryId, SweepBegin, SweepEnd
from proxychat_core.source import LOCAL_SLOT, Batch, SlotEvent
from proxychat_core.state import Country, Federation, Store
from test_reconcile import K, FakeGuild, abc_setup, embassy, make_bot


def ready(bot, guild, name="Test Server"):
    guild.name = name
    bot.is_ready = lambda: True
    bot.connected = bot.ever_connected = True
    return bot


def snap(bot):
    return asyncio.run(status.bot_snapshot(bot))


def name_members(guild, **names):
    for uid, name in names.items():
        guild.members[int(uid[1:])].display_name = name


def test_snapshot_names_players_as_in_the_server(tmp_path):
    guild, bot, game, _ = abc_setup(tmp_path)
    ready(bot, guild)
    name_members(guild, u101="Ann", u102="Bo (Tzynn)", u103="Cy")
    game.claims[555] = 1            # left the server
    s = snap(bot)
    assert s.guild_name == "Test Server" and s.game_key == K and s.connected
    rows = {e.name: e for e in s.empires}
    assert rows["Rocks"].claimed_by == ["(left the server)", "Ann"]
    assert rows["Tzynn Empire"].claimed_by == ["Bo (Tzynn)"]
    assert rows["Tzynn Empire"].comms == ["Glebsig", "Rocks"]
    assert rows["Rocks"].embassy == "Rocks" and rows["Rocks"].in_embassy == 0
    assert {c.name: c.kind for c in s.channels} == {"Rocks": "Embassy", "Tzynn Empire": "Embassy",
                                                   "Glebsig": "Embassy"}


def test_snapshot_shows_who_an_embassy_is_hidden_from_and_why(tmp_path):
    guild, bot, game, b_channel = abc_setup(tmp_path)
    ready(bot, guild)
    name_members(guild, u101="Ann", u102="Bo", u103="Cy")
    b_channel.join(guild.members[101])          # A sits in B's channel: hidden from C
    asyncio.run(bot.reconcile())
    s = snap(bot)
    tzynn = next(c for c in s.channels if c.name == "Tzynn Empire")
    assert tzynn.occupants == ["Ann"]
    assert tzynn.hidden_from == ["Cy (no comms with Rocks)"]
    assert next(e for e in s.empires if e.name == "Tzynn Empire").in_embassy == 1


def test_snapshot_federation_council_quadrant_and_session(tmp_path):
    guild, bot, game, _ = abc_setup(tmp_path)
    ready(bot, guild)
    game.federations = {7: Federation(7, "Star League", {1}, {2})}
    game.council, game.quadrants, game.galcom_formed = {2}, {1: "NE"}, True
    asyncio.run(bot.reconcile())
    s = snap(bot)
    rows = {e.name: e for e in s.empires}
    assert rows["Rocks"].federation == "Star League" and rows["Rocks"].quadrant == "North East"
    assert rows["Tzynn Empire"].federation == "Star League (associate)" and rows["Tzynn Empire"].council
    kinds = {c.name: c.kind for c in s.channels}
    assert kinds["Star League"] == "Federation" and kinds["Galactic Council"] == "Room"
    assert s.galcom == "Formed, Senate not in session"

    asyncio.run(bot.end_session())
    s = snap(bot)
    assert s.paused and all(c.kind == "Being removed" for c in s.channels)


def test_snapshot_before_discord_is_ready(tmp_path):
    bot, game = make_bot(FakeGuild([101]), tmp_path)
    game.claims = {101: 1}
    s = snap(bot)                 # not logged in: still shows the game, no names
    assert not s.connected and not s.reconnecting and s.guild_name == ""
    assert s.game_key == K and s.empires[0].claimed_by == ["(left the server)"]
    assert status.banner(True, s)[0] == status.BLUE


def test_apply_batch_tracks_sweeps_and_live_events(tmp_path):
    bot, _ = make_bot(FakeGuild([]), tmp_path)
    slot = bot.only_slot()
    events = [SlotEvent(LOCAL_SLOT, "2200.2.1", r) for r in
              (SweepBegin(K), CountryId(K, 1, True, "Rocks", "r"), SweepEnd(K))]
    asyncio.run(bot.apply_batch(Batch(events, replay=True)))
    assert slot.last_sweep_date == "2200.2.1" and slot.last_event_at is None   # replayed: not "live"
    before = time.time()
    asyncio.run(bot.apply_batch(Batch([SlotEvent(LOCAL_SLOT, "2200.3.1", SweepBegin(K))])))
    assert slot.last_event_at >= before and slot.last_sweep_date == "2200.2.1"


def test_permission_findings_kept_for_the_window(tmp_path):
    guild, bot, game, _ = abc_setup(tmp_path)
    ready(bot, guild)
    s = snap(bot)
    assert s.permissions_checked and s.missing_permissions == [] and s.category == "Proxy Chat"


def test_resync_refreshes_member_lookups(tmp_path):
    guild = FakeGuild([101])
    bot, _ = make_bot(guild, tmp_path)
    bot._members[(guild.id, 101)] = "stale"
    bot.resync()
    assert bot._members == {} and bot.only_slot().dirty and bot.dirty.is_set()


def test_session_texts_shared_with_the_slash_commands(tmp_path):
    assert session_end_preview(K).startswith(f"Ending the session for game `{K}`")
    assert "Claims are cleared" in session_end_preview(K, clear_claims=True)
    assert session_end_preview(None).startswith("Ending the session for game `-`")
    assert session_end_result(3, 2, True) == ("Session ended: 3 channel(s) will be removed. Cleared 2 claim(s). "
                                              "They come back when the game sends its next event.")
    bot, game = make_bot(FakeGuild([]), tmp_path)
    game.claims = {101: 1, 102: 2}
    assert session_start_result(4, game) == "Session started: 4 voice channel(s) ready for 2 claim(s)."


def test_banner_states(tmp_path):
    assert status.banner(False, None) == (status.GREY, "Not running. Press Start bot.")
    assert status.banner(False, None, "no token") == (status.RED, "Can't start: no token")
    s = status.Snapshot(connected=True, guild_id=5)
    assert status.banner(True, s)[0] == status.RED                     # not in that server
    s.guild_name = "Server"
    assert status.banner(True, s)[1].startswith("Connected. Waiting for Stellaris")
    s.game_key, s.last_date = K, "2201.1.1"
    assert status.banner(True, s) == (status.GREEN, f"Running: game {K}, 2201.1.1.")
    s.paused = True
    assert status.banner(True, s)[0] == status.AMBER
    s.missing_permissions = ["connect"]
    assert "connect" in status.banner(True, s)[1]
    s.connected, s.reconnecting = False, True
    assert status.banner(True, s)[1] == "Lost connection to Discord. Reconnecting..."


def test_offline_snapshot_for_dry_runs(tmp_path):
    store = Store()
    store.current_key = K
    store.game(K).countries[1] = Country(1, "Rocks", "r", False)
    s = status.offline_snapshot(store, tmp_path / "game.log")
    assert s.dry_run and not s.log_exists and s.empires[0].name == "Rocks" and not s.empires[0].player
    assert status.banner(True, s)[0] == status.GREEN


def test_config_helpers_never_need_the_token_value(tmp_path):
    (tmp_path / "config.example.toml").write_text("", encoding="utf-8")
    test = tmp_path / "config.toml"
    test.write_text('[discord]\ntoken = "abc"\nguild_id = 5\n', encoding="utf-8")
    other = tmp_path / "config.other.toml"
    other.write_text("[discord]\nguild_id = 0\n", encoding="utf-8")
    assert [p.name for p in config_files(tmp_path)] == ["config.other.toml", "config.toml"]
    assert token_source(test) == "config.toml" and token_source(other) is None
    assert startup_problems(load_config(test), test) == []
    problems = startup_problems(load_config(other), other)
    assert len(problems) == 2 and all("abc" not in p for p in problems)


def test_dry_runner_reads_game_log(tmp_path):
    pytest.importorskip("tkinter")
    from proxychat_bot.gui import DryRunner
    log_path = tmp_path / "game.log"
    prefix = "[10:50:45][effect_impl.cpp:22217]: [2203.12.4] Log effect, file: events/proxychat_events.txt line: 16. "
    log_path.write_text("".join(f"{prefix}PROXYCHAT|{t}\n" for t in
                                (f"SWEEP_BEGIN|{K}", f"ID|{K}|1|H|Rocks|Ruler", f"SWEEP_END|{K}")), encoding="utf-8")
    bot, _ = make_bot(FakeGuild([]), tmp_path)
    cfg = bot.cfg
    cfg.log_path, cfg.poll_seconds = log_path, 0.05
    runner = DryRunner(cfg)
    runner.start()
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            s = runner.snapshot().result()
            if s.game_key:
                break
            time.sleep(0.05)
    finally:
        runner.stop()
        runner.thread.join(5)
    assert s.game_key == K and [e.name for e in s.empires] == ["Rocks"] and s.last_sweep_date == "2203.12.4"
    assert not runner.running and runner.error is None


def test_chunk_lines_packs_whole_lines_under_the_limit():
    from proxychat_bot.bot import chunk_lines
    lines = [f"**Empire {i}**: comms with " + ", ".join(f"Neighbour {j}" for j in range(20)) for i in range(30)]
    chunks = chunk_lines(lines)
    assert len(chunks) > 1
    assert all(len(c) <= 2000 for c in chunks)
    assert "\n".join(chunks).split("\n") == lines


def test_chunk_lines_splits_one_overlong_line_at_commas():
    from proxychat_bot.bot import chunk_lines
    line = "**Big Empire**: comms with " + ", ".join(f"Some Empire Name {j}" for j in range(200))
    chunks = chunk_lines(["header", line])
    assert all(len(c) <= 2000 for c in chunks)
    assert chunks[0].startswith("header\n")
    assert all(c.rstrip().endswith(",") for c in chunks[:-1])
    assert "Some Empire Name 199" in chunks[-1]


def test_chunk_lines_short_and_empty():
    from proxychat_bot.bot import chunk_lines
    assert chunk_lines(["a", "b"]) == ["a\nb"]
    assert chunk_lines([]) == [""]
