"""Tests for idle prompt-cache compaction (owner-tmux + M8-reusable core)."""
from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from homebase import idle_compact as ic

CODEX_BIG = "  OpenAI Codex (v0.173.0)\n\n› Ask Codex to do something\n\n  gpt-6.2-sol  ·  220k / 400k tokens\n"
CODEX_SMALL = "  OpenAI Codex (v0.173.0)\n\n› Ask Codex to do something\n\n  gpt-6.2-sol  ·  80k / 400k tokens\n"
CODEX_PCT = "  OpenAI Codex (v0.173.0)\n\n› \n\n  gpt-6.2-sol  ·  40% context left\n"
CODEX_UNKNOWN = "  OpenAI Codex (v0.173.0)\n\n› \n\n  gpt-6.2-sol\n"


def make_bot(tmp_path: Path, **overrides) -> ic.BotConfig:
    base = dict(
        name="codexbot",
        enabled=True,
        adapter="codex",
        profile="codex-jakpc",
        handle="codexbot",
        tmux_target="=codexbot:",
        lock_path=tmp_path / "codexbot.lock",
        ttl_seconds=1800,
        lead_seconds=360,
        min_buffer_seconds=60,
        min_context_tokens=200_000,
        min_delta_tokens=25_000,
        quiet_seconds=0.0,
        skip_if_attached=True,
        handoff_save=False,
        handoff="",
        dry_run=False,
    )
    base.update(overrides)
    return ic.BotConfig(**base)


def fake_tmux(
    *,
    pane_id: str = "%17",
    command: str = "codex",
    activity_ts: int = 1000,
    attached: int = 0,
    captures: list[str] | None = None,
    sent: list[list[str]] | None = None,
    fail_display: bool = False,
):
    screens = list(captures or [CODEX_BIG])
    idx = {"n": 0}

    def runner(argv: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess:
        if "display-message" in argv:
            if fail_display:
                return subprocess.CompletedProcess(argv, 1, "", "can't find session")
            return subprocess.CompletedProcess(argv, 0, f"{pane_id}\t{command}\t{activity_ts}\t{attached}\n", "")
        if "capture-pane" in argv:
            out = screens[min(idx["n"], len(screens) - 1)]
            idx["n"] += 1
            return subprocess.CompletedProcess(argv, 0, out, "")
        if "send-keys" in argv:
            if sent is not None:
                sent.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 1, "", f"unexpected: {argv}")

    return runner


# ------------------------------------------------------------------ config & validation


def test_default_config_codexbot_only_200k_dry_run_and_handoff_off(tmp_path):
    cfg_path = tmp_path / "idle-compact.toml"
    assert ic.init_config(cfg_path, tmp_path) is True
    assert cfg_path.stat().st_mode & 0o777 == 0o600
    assert ic.init_config(cfg_path, tmp_path) is False  # never overwrites

    cfg = ic.load_config(cfg_path)
    assert cfg.dry_run is True
    assert list(cfg.bots.keys()) == ["codexbot"]
    bot = cfg.bots["codexbot"]
    assert bot.enabled is True
    assert bot.adapter == "codex"
    assert bot.min_context_tokens == 200_000
    assert bot.handoff_save is False
    assert bot.handoff == ""
    assert bot.skip_if_attached is True


def test_config_validation_refuses_dev_and_bad_settings(tmp_path):
    bad_cases = [
        'dry_run = true\n[bots.x]\ntmux_target = "=dev:"\n',
        'dry_run = true\n[bots.x]\nadapter = "unknown"\n',
        'dry_run = true\n[bots.x]\nttl_seconds = 600\nlead_seconds = 600\n',
        'dry_run = true\n[bots.x]\nhandoff_save = true\nhandoff = ""\n',
        'dry_run = true\n[bots.x]\nskip_before_cron = ["bad cron"]\n',
        'dry_run = true\n[bots.x]\nskip_windows = ["25:00-26:00"]\n',
    ]
    for i, text in enumerate(bad_cases):
        p = tmp_path / f"bad_{i}.toml"
        p.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError):
            ic.load_config(p)


# ------------------------------------------------------------------ context & transcript parsers


def test_parse_context_tokens_and_fail_closed():
    assert ic.parse_context_tokens(CODEX_BIG.splitlines()) == 220_000
    assert ic.parse_context_tokens(["context: 245.5k tokens"]) == 245_500
    assert ic.parse_context_tokens(["210,000 / 400,000"]) == 210_000
    # Percentage left requires context_window_tokens; without it, fails closed (None).
    assert ic.parse_context_tokens(CODEX_PCT.splitlines()) is None
    assert ic.parse_context_tokens(CODEX_PCT.splitlines(), context_window_tokens=400_000) == 240_000
    assert ic.parse_context_tokens(["step 1/3 complete"]) is None
    assert ic.parse_context_tokens(CODEX_UNKNOWN.splitlines()) is None


def test_estimate_transcript_tokens_for_codex_claude_and_agy(tmp_path):
    codex_dir = tmp_path / "codex"
    codex_dir.mkdir()
    rollout = codex_dir / "rollout-2026-12-05.jsonl"
    rollout.write_text(
        json.dumps({"timestamp": "2026-12-05T10:00:00Z", "payload": {"info": {"last_token_usage": {"input_tokens": 230_000}}}})
        + "\n",
        encoding="utf-8",
    )
    tokens, ts = ic.estimate_transcript_tokens("codex", codex_dir)
    assert tokens == 230_000 and ts is not None

    claude_file = tmp_path / "claude.jsonl"
    claude_file.write_text(
        json.dumps({
            "timestamp": "2026-12-05T10:00:00Z",
            "message": {"usage": {"input_tokens": 5_000, "cache_read_input_tokens": 205_000, "cache_creation_input_tokens": 10_000}},
        })
        + "\n",
        encoding="utf-8",
    )
    tokens, _ = ic.estimate_transcript_tokens("claude", claude_file)
    assert tokens == 220_000

    agy_file = tmp_path / "transcript.jsonl"
    payload = "x" * 1000
    agy_file.write_text(
        "old-stuff" * 500 + "\n<CONTEXT_SUMMARY>\n" + json.dumps({"created_at": "2026-12-05T10:00:00Z", "content": payload}) + "\n",
        encoding="utf-8",
    )
    tokens, _ = ic.estimate_transcript_tokens("antigravity", agy_file)
    assert tokens is not None and 250 <= tokens <= 350


# ------------------------------------------------------------------ safety & skip gates


def test_window_boundaries_skip_too_soon_and_expired_caches(tmp_path):
    bot = make_bot(tmp_path)  # ttl=1800, lead=360, buffer=60 -> active window [1440, 1740)
    now = 5000.0
    # Too soon: idle 1439 s (< 1440)
    d1 = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=int(now - 1439)))
    assert (d1.action, d1.reason) == ("skip", "too_soon")
    # In window: idle 1500 s (25 min)
    d2 = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=int(now - 1500)))
    assert (d2.action, d2.reason) == ("would_compact", "dry_run")
    # Already expired: idle 1740 s (>= 1800 - 60) -> MUST skip, never cold-compact
    d3 = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=int(now - 1740)))
    assert (d3.action, d3.reason) == ("skip", "cache_already_expired")


def test_context_floor_unknown_size_and_delta_gates(tmp_path):
    bot = make_bot(tmp_path)
    now = 5000.0
    act = int(now - 1500)

    # Unknown size fails closed
    d_unk = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act, captures=[CODEX_UNKNOWN]))
    assert (d_unk.action, d_unk.reason) == ("skip", "unknown_context_size")

    # Below 200k floor skips
    d_small = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act, captures=[CODEX_SMALL]))
    assert (d_small.action, d_small.reason) == ("skip", "context_too_small")

    # Delta since previous compact too small (< 25k) skips
    state = {"codexbot": {"last_compacted_at": 1000.0, "last_compacted_turn_ts": 500.0, "post_compact_tokens": 205_000}}
    d_delta = ic.check_one(bot, state, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act, captures=[CODEX_BIG]))
    assert (d_delta.action, d_delta.reason) == ("skip", "delta_too_small")


def test_pane_dialog_busy_composer_quiet_lock_owner_hub_and_wake_gates(tmp_path):
    now = 5000.0
    act = int(now - 1500)
    bot = make_bot(tmp_path)

    # Wrong command (bare shell)
    d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(command="bash", activity_ts=act))
    assert d.reason == "wrong_pane_command"

    # Permission prompt
    prompt_screen = "Would you like to run the following command?\n 1. Yes, proceed\n› 1. Yes\n  220k / 400k\n"
    d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act, captures=[prompt_screen]))
    assert d.reason == "permission_prompt"

    # Busy / active turn
    busy_screen = "• Working (4s) · esc to interrupt\n› \n  220k / 400k\n"
    d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act, captures=[busy_screen]))
    assert d.reason == "turn_active"

    # Composer missing
    no_box = "  OpenAI Codex\n  Sign in to continue\n  220k / 400k\n"
    d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act, captures=[no_box]))
    assert d.reason == "composer_missing"

    # Composer has unsent user text
    dirty = CODEX_BIG.replace("› Ask Codex to do something", "› fix the failing test")
    d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act, captures=[dirty]))
    assert d.reason == "composer_not_empty"

    # Quiet-screen check catches streaming output between captures
    changed = CODEX_BIG + "streaming...\n"
    d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act, captures=[CODEX_BIG, changed]))
    assert d.reason == "pane_active"

    # Attached owner client skips
    d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act, attached=1))
    assert d.reason == "owner_attached"

    # Pending board or channel work skips
    d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act),
                     hub_probe=lambda _: ic.HubSnapshot(pending_board=True))
    assert d.reason == "pending_board_work"
    d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act),
                     hub_probe=lambda _: ic.HubSnapshot(pending_channel=True))
    assert d.reason == "pending_channel_work"

    # Upcoming cron wake (07:25 UTC -> cron 30 7 * * * is 5 min away, inside 10 min margin)
    wake_dt = datetime(2026, 12, 5, 7, 25, tzinfo=timezone.utc)
    bot_cron = make_bot(tmp_path, skip_before_cron=("30 7 * * *",), upcoming_wake_margin_seconds=600)
    d = ic.check_one(bot_cron, {}, global_dry_run=True, now_ts=now, now_dt=wake_dt, tmux_run=fake_tmux(activity_ts=act))
    assert d.reason == "upcoming_wake"

    # Skip window (07:20-07:40)
    bot_win = make_bot(tmp_path, skip_windows=("07:20-07:40",))
    d = ic.check_one(bot_win, {}, global_dry_run=True, now_ts=now, now_dt=wake_dt, tmux_run=fake_tmux(activity_ts=act))
    assert d.reason == "upcoming_wake"

    # Non-blocking flock contention (e.g. message_bot is typing)
    lock_fd = os.open(bot.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        d = ic.check_one(bot, {}, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=act))
        assert d.reason == "locked"
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


# ------------------------------------------------------------------ dry-run & live send


def test_dry_run_logs_every_decision_and_never_sends_keys(tmp_path, caplog):
    sent: list[list[str]] = []
    bot = make_bot(tmp_path)
    now = 5000.0
    state: dict = {}
    with caplog.at_level(logging.INFO, logger="homebase.idle_compact"):
        d_fire = ic.check_one(bot, state, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=int(now - 1500), sent=sent))
        d_skip = ic.check_one(bot, state, global_dry_run=True, now_ts=now, tmux_run=fake_tmux(activity_ts=int(now - 100), sent=sent))
    assert d_fire.action == "would_compact" and d_skip.action == "skip" and d_skip.reason == "too_soon"
    assert sent == []
    assert "last_compacted_at" not in state["codexbot"]
    assert "action=would_compact reason=dry_run" in caplog.text
    assert "action=skip reason=too_soon" in caplog.text


def test_live_send_pins_pane_supports_m8_socket_and_prevents_double_compact(tmp_path):
    sent: list[list[str]] = []
    bot = make_bot(tmp_path, tmux_socket="/run/homebase-bot-codex/tmux.sock", tmux_target="=bot:")
    typed = CODEX_BIG.replace("› Ask Codex to do something", "› /compact")
    submitted = CODEX_BIG.replace("220k / 400k", "35k / 400k")
    # Capture order: inspect -> quiet-check -> confirm typed -> pre-Enter dialog check -> post-Enter retry check
    runner = fake_tmux(
        pane_id="%42",
        activity_ts=3500,
        captures=[CODEX_BIG, CODEX_BIG, typed, typed, submitted],
        sent=sent,
    )
    state: dict = {}
    d = ic.check_one(bot, state, global_dry_run=False, now_ts=5000.0, tmux_run=runner, sleep=lambda _: None)
    assert (d.action, d.reason) == ("compacted", "ok")
    assert sent == [
        ["tmux", "-S", "/run/homebase-bot-codex/tmux.sock", "send-keys", "-t", "%42", "-l", "/compact"],
        ["tmux", "-S", "/run/homebase-bot-codex/tmux.sock", "send-keys", "-t", "%42", "Enter"],
    ]

    # Immediately afterwards (compact settled at 5020, now 6520 = 25 min later), must NOT double-compact!
    d2 = ic.check_one(
        bot,
        state,
        global_dry_run=False,
        now_ts=6520.0,
        tmux_run=fake_tmux(pane_id="%42", activity_ts=5020, captures=[CODEX_BIG]),
        sleep=lambda _: None,
    )
    assert (d2.action, d2.reason) == ("skip", "already_compacted")

    # After a real new turn past compact_settle_seconds (5200, new screen text) and 25 min idle (6700), re-arms!
    sent.clear()
    new_turn = CODEX_BIG.replace("220k / 400k", "235k / 400k")
    new_typed = new_turn.replace("› Ask Codex to do something", "› /compact")
    d3 = ic.check_one(
        bot,
        state,
        global_dry_run=False,
        now_ts=6700.0,
        tmux_run=fake_tmux(pane_id="%42", activity_ts=5200, captures=[new_turn, new_turn, new_typed, new_typed, submitted], sent=sent),
        sleep=lambda _: None,
    )
    assert (d3.action, d3.reason) == ("compacted", "ok")


def test_dialog_popup_aborts_before_enter_and_swallowed_enter_retries_once(tmp_path):
    bot = make_bot(tmp_path)
    typed = CODEX_BIG.replace("› Ask Codex to do something", "› /compact")
    dialog = "Would you like to run the following command?\n 1. Yes, proceed\n› 1. Yes\n"

    # Dialog pops up after typing /compact -> must NOT send Enter
    sent_abort: list[list[str]] = []
    d_abort = ic.check_one(
        bot,
        {},
        global_dry_run=False,
        now_ts=5000.0,
        tmux_run=fake_tmux(activity_ts=3500, captures=[CODEX_BIG, CODEX_BIG, typed, dialog], sent=sent_abort),
        sleep=lambda _: None,
    )
    assert (d_abort.action, d_abort.reason) == ("skip", "send_failed")
    assert all("Enter" not in cmd for cmd in sent_abort)

    # Swallowed Enter (typed still in composer after first Enter) -> retries Enter exactly once
    sent_retry: list[list[str]] = []
    d_retry = ic.check_one(
        bot,
        {},
        global_dry_run=False,
        now_ts=5000.0,
        tmux_run=fake_tmux(activity_ts=3500, captures=[CODEX_BIG, CODEX_BIG, typed, typed, typed], sent=sent_retry),
        sleep=lambda _: None,
    )
    assert (d_retry.action, d_retry.reason) == ("compacted", "ok")
    assert [cmd[-1] for cmd in sent_retry] == ["/compact", "Enter", "Enter"]


def test_screen_hash_fallback_handles_clock_redraws_and_cli_has_no_live_flag(tmp_path):
    bot = make_bot(tmp_path)
    state: dict = {}
    # Tick 1 at t=3500: records initial screen hash at 3500
    d1 = ic.check_one(bot, state, global_dry_run=True, now_ts=3500.0, tmux_run=fake_tmux(activity_ts=3500))
    assert d1.reason == "too_soon"
    # Tick 2 at t=5000 (25 min later): TUI redraw kept pane_activity == 5000, but screen text never changed!
    d2 = ic.check_one(bot, state, global_dry_run=True, now_ts=5000.0, tmux_run=fake_tmux(activity_ts=5000))
    assert (d2.action, d2.reason) == ("would_compact", "dry_run")
    assert d2.idle_seconds == 1500

    # CLI `run` must reject any attempt to flip dry_run off via flag
    with pytest.raises(SystemExit):
        ic.main(["run", "--no-dry-run"])


def test_handoff_save_opt_in_two_step_and_fallback(tmp_path):
    bot = make_bot(tmp_path, handoff_save=True, handoff="codexbot-main")
    typed_compact = CODEX_BIG.replace("› Ask Codex to do something", "› /compact")
    typed_hf = CODEX_BIG.replace("› Ask Codex to do something", "› [homebase] Before idle compaction")
    submitted = CODEX_BIG.replace("220k / 400k", "35k / 400k")

    # 1. When handoff store/scope is unavailable -> degrades cleanly to plain /compact
    sent: list[list[str]] = []
    d_fb = ic.check_one(
        bot,
        {},
        global_dry_run=False,
        now_ts=5000.0,
        tmux_run=fake_tmux(activity_ts=3500, captures=[CODEX_BIG, CODEX_BIG, typed_compact, typed_compact, submitted], sent=sent),
        hub_probe=lambda _: ic.HubSnapshot(handoff_writable=False),
        sleep=lambda _: None,
    )
    assert (d_fb.action, d_fb.note) == ("compacted", "handoff_unavailable_fallback_plain_compact")
    assert sent[0][-1] == "/compact"

    # 2. When handoff store + scope exist -> tick 1 requests save_handoff, tick 2 waits, tick 3 sends /compact
    state: dict = {}
    sent.clear()
    d1 = ic.check_one(
        bot,
        state,
        global_dry_run=False,
        now_ts=5000.0,
        tmux_run=fake_tmux(activity_ts=3600, captures=[CODEX_BIG, CODEX_BIG, typed_hf, typed_hf, CODEX_BIG], sent=sent),
        hub_probe=lambda _: ic.HubSnapshot(handoff_writable=True, handoff_revision=4),
        sleep=lambda _: None,
    )
    assert (d1.action, d1.handoff) == ("handoff_requested", "codexbot-main")
    assert "save_handoff" in sent[0][-1]

    # Tick 2: revision still 4, within timeout -> waits
    d2 = ic.check_one(
        bot,
        state,
        global_dry_run=False,
        now_ts=5060.0,
        tmux_run=fake_tmux(activity_ts=5010, captures=[CODEX_BIG]),
        hub_probe=lambda _: ic.HubSnapshot(handoff_writable=True, handoff_revision=4),
        sleep=lambda _: None,
    )
    assert (d2.action, d2.reason) == ("skip", "handoff_save_in_progress")

    # Tick 3: revision bumped to 5 -> sends /compact and clears handoff_pending
    sent.clear()
    d3 = ic.check_one(
        bot,
        state,
        global_dry_run=False,
        now_ts=5120.0,
        tmux_run=fake_tmux(activity_ts=5040, captures=[CODEX_BIG, CODEX_BIG, typed_compact, typed_compact, submitted], sent=sent),
        hub_probe=lambda _: ic.HubSnapshot(handoff_writable=True, handoff_revision=5),
        sleep=lambda _: None,
    )
    assert (d3.action, d3.reason) == ("compacted", "ok")
    assert sent[0][-1] == "/compact"
    assert "handoff_pending" not in state["codexbot"]


# ------------------------------------------------------------------ read-only hub.db probe


def test_probe_hub_db_read_only_board_channels_duet_and_handoff(tmp_path):
    db_path = tmp_path / "hub.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE mcp_agents (name TEXT PRIMARY KEY, scope TEXT, last_used_at TEXT);
        CREATE TABLE board_posts (id INTEGER PRIMARY KEY, reply_to INTEGER, author TEXT, body TEXT, status TEXT);
        CREATE TABLE board_seen (thread_id INTEGER, handle TEXT, seen_upto INTEGER);
        CREATE TABLE channel_messages (target TEXT, id INTEGER, sender TEXT, text TEXT, created INTEGER, closed INTEGER);
        CREATE TABLE channel_replies (target TEXT, id INTEGER, seq INTEGER, text TEXT, at TEXT, final INTEGER);
        CREATE TABLE handoffs (name TEXT PRIMARY KEY, revision INTEGER);
        INSERT INTO mcp_agents VALUES ('codex-jakpc', 'board:read handoff:write', '2026-12-05T10:00:00+00:00');
        INSERT INTO board_posts VALUES (10, NULL, 'jak', '@codexbot please check this', 'open');
        INSERT INTO channel_messages VALUES ('codex-jakpc', 1, 'grokbot', 'hi', 1700000000, NULL);
        INSERT INTO handoffs VALUES ('codexbot-main', 7);
        """
    )
    conn.commit()
    conn.close()

    bot = make_bot(tmp_path, handoff_save=True, handoff="codexbot-main")
    snap = ic.probe_hub_db(db_path, bot)
    assert snap.pending_board is True
    assert snap.pending_channel is True
    assert snap.handoff_writable is True
    assert snap.handoff_revision == 7
    assert snap.last_activity_ts is not None

    # Mark board thread seen and close channel message -> both clear
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO board_seen VALUES (10, 'codexbot', 10)")
    conn.execute("UPDATE channel_messages SET closed = 1700000100")
    conn.commit()
    conn.close()
    snap2 = ic.probe_hub_db(db_path, bot)
    assert snap2.pending_board is False and snap2.pending_channel is False

    # Legacy duet dir unanswered message triggers pending_channel
    duet_dir = tmp_path / "duet" / "codexbot"
    duet_dir.mkdir(parents=True)
    (duet_dir / "messages.jsonl").write_text(json.dumps({"id": 3, "typed": "2026-12-05T11:00:00+00:00"}) + "\n", encoding="utf-8")
    (duet_dir / "inbox.json").write_text("{}", encoding="utf-8")
    bot_duet = make_bot(tmp_path, lock_path=duet_dir / ".lock")
    assert ic.probe_hub_db(db_path, bot_duet).pending_channel is True
    (duet_dir / "inbox.json").write_text(json.dumps({"3": [{"final": True, "at": "2026-12-05T11:01:00+00:00"}]}), encoding="utf-8")
    assert ic.probe_hub_db(db_path, bot_duet).pending_channel is False


# ------------------------------------------------------------------ systemd timer management


def test_timer_on_off_status_and_unmanaged_refusal(tmp_path):
    root = tmp_path / "repo"
    units = tmp_path / "systemd"
    cfg_path = tmp_path / "data" / "idle-compact.toml"
    state_path = tmp_path / "data" / "idle-compact-state.json"
    calls: list[tuple[str, ...]] = []
    lines: list[str] = []

    def fake_ctl(*args: str) -> int:
        calls.append(args)
        return 0

    assert ic.timer_on(root, cfg_path, data_dir=tmp_path / "data", systemctl=fake_ctl, folder=units, say=lines.append) == 0
    assert cfg_path.exists() and ic.load_config(cfg_path).dry_run is True
    svc = (units / f"{ic.TIMER_NAME}.service").read_text(encoding="utf-8")
    tmr = (units / f"{ic.TIMER_NAME}.timer").read_text(encoding="utf-8")
    assert svc.startswith(ic.MARK) and "idle-compact run" in svc
    assert tmr.startswith(ic.MARK) and "Persistent=false" in tmr and "OnUnitActiveSec=2min" in tmr
    assert ("enable", "--now", f"{ic.TIMER_NAME}.timer") in calls

    status_out: list[str] = []
    assert ic.timer_status(cfg_path, state_path, folder=units, say=status_out.append) == 0
    assert any("dry_run=true" in ln for ln in status_out)
    assert any("codexbot:" in ln for ln in status_out)

    assert ic.timer_off(systemctl=fake_ctl, folder=units, say=lines.append) == 0
    assert not (units / f"{ic.TIMER_NAME}.service").exists()
    assert not (units / f"{ic.TIMER_NAME}.timer").exists()

    # Unmanaged unit is refused by both on and off
    (units / f"{ic.TIMER_NAME}.timer").write_text("[Unit]\nDescription=custom\n", encoding="utf-8")
    with pytest.raises(ic.IdleCompactError, match="unmanaged"):
        ic.timer_on(root, cfg_path, systemctl=fake_ctl, folder=units)
    with pytest.raises(ic.IdleCompactError, match="unmanaged"):
        ic.timer_off(systemctl=fake_ctl, folder=units)
    (units / f"{ic.TIMER_NAME}.timer").unlink()

    # No systemd user manager -> writes nothing
    with pytest.raises(ic.IdleCompactError, match="systemd user services"):
        ic.timer_on(root, cfg_path, systemctl=lambda *_: 1, folder=units)
    assert not (units / f"{ic.TIMER_NAME}.timer").exists()


def test_unreadable_duet_mailbox_counts_as_pending(tmp_path):
    duet = tmp_path / "duet" / "codexbot"
    duet.mkdir(parents=True)
    (duet / "messages.jsonl").write_text('{"id": 1, "typed": "2026-12-05T10:00:00Z"}\nnot json\n', encoding="utf-8")
    assert ic._pending_duet_file(duet)[0] is True
    (duet / "messages.jsonl").write_text('{"id": 1}\n', encoding="utf-8")
    (duet / "inbox.json").write_text('{"1": [{"final": true}', encoding="utf-8")  # truncated mid-write
    assert ic._pending_duet_file(duet)[0] is True
    (duet / "inbox.json").write_text('{"1": [{"final": true, "at": "2026-12-05T10:01:00Z"}]}', encoding="utf-8")
    assert ic._pending_duet_file(duet)[0] is False


def test_owner_attaching_during_the_quiet_wait_stops_the_send(tmp_path):
    now = 5000.0
    bot = make_bot(tmp_path, quiet_seconds=5.0)
    sent: list[list[str]] = []
    runners = {"idle": fake_tmux(activity_ts=int(now - 1500), sent=sent),
               "attached": fake_tmux(activity_ts=int(now - 1500), attached=1, sent=sent)}
    which = {"now": "idle"}

    def tmux_run(argv, *, input_text=None):
        return runners[which["now"]](argv, input_text=input_text)

    def sleep(_seconds):
        which["now"] = "attached"  # Jak attaches while the checker waits for a quiet screen

    d = ic.check_one(bot, {}, global_dry_run=False, now_ts=now, tmux_run=tmux_run, sleep=sleep)
    assert d.reason == "owner_attached" and sent == []


def test_codex_rotating_placeholder_hints_count_as_an_empty_composer(tmp_path):
    bot = make_bot(tmp_path)
    for hint in ("Summarize recent commits", "Use /skills to list available skills", "Ask Codex to do something"):
        assert ic._composer_is_empty(hint, bot, "codex")
    assert not ic._composer_is_empty("fix the failing test", bot, "codex")
    assert not ic._composer_is_empty("[from Duet #3] hi", bot, "codex")
