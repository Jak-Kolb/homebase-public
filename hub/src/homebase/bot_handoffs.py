"""Automatic bot handoff store, state machine, mailbox delivery, and isolated drill.

Tables are created once at startup in homebase.db.SCHEMA (never per request).
Public defaults are neutral; owner-specific thresholds, pools, receiver order, and default holds
come from the private TOML config (HOMEBASE_BOT_HANDOFFS_CONFIG).
"""
from __future__ import annotations

import base64
import json
import logging
import time
import tomllib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from homebase.auth import iso, now, parse_iso
from homebase.bot_usage import (
    CANT_READ_LIMIT,
    MAX_BUNDLE_BYTES,
    MAX_PATCH_BYTES,
    UsageReading,
    WorktreeArtifact,
    added_lines_only,
    check_text_and_plugins,
    normalize_window_id,
    resolve_window_id,
    scan_bundle_b64,
)
from homebase.db import Database
from homebase.secret_scan import find_secret

log = logging.getLogger(__name__)
_LOGGED_OFFER_SKIPS: set[tuple[int, str]] = set()

UNKNOWN_ACCOUNT = "unknown account"

PERMISSION_NOTICE = (
    "A handoff passes work on, never permission. Owner approvals, push/deploy limits, "
    "and 'ask first' rules do not travel as a yes."
)


class HandoffWorkError(ValueError):
    pass


_ALLOWED_TOP_KEYS = frozenset({"thresholds", "pools", "receiver_order", "held_bots", "aliases"})
_ALLOWED_THRESHOLD_KEYS = frozenset({
    "trigger_5h_pct",
    "trigger_weekly_pct",
    "headroom_5h_pct",
    "headroom_weekly_pct",
    "max_moves",
    "stale_after_seconds",
    "offer_timeout_seconds",
    "offer_retry_cooldown_seconds",
    "runner_live_seconds",
})


@dataclass(frozen=True)
class HandoffConfig:
    trigger_5h_pct: float = 95.0
    trigger_weekly_pct: float = 98.0
    headroom_5h_pct: float = 85.0
    headroom_weekly_pct: float = 90.0
    max_moves: int = 3
    stale_after_seconds: int = 1800
    offer_timeout_seconds: int = 300
    # A bot that let an offer time out, or could not be reached, is not offered it again for this long.
    offer_retry_cooldown_seconds: int = 900
    # A receiver (or drill bot) must have ticked in bot_runner_state within this many seconds.
    # Runners tick every 15 s; the 120 s back-off only applies while the hub itself is unreachable,
    # so 180 s tolerates one full back-off plus margin without offering work to a stopped bot.
    runner_live_seconds: int = 180
    default_held_bots: frozenset[str] = field(default_factory=frozenset)
    receiver_order: tuple[str, ...] = field(default_factory=tuple)
    bot_pools: dict[str, str] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)
    config_error: str = ""

    @classmethod
    def from_toml(cls, path: Path | str | None) -> "HandoffConfig":
        """Strictly parse bot-handoffs.toml; unknown or misplaced keys raise ValueError."""
        if not path:
            raise ValueError("No bot-handoffs config path configured.")
        p = Path(path)
        if not p.is_file():
            raise ValueError(f"Bot handoffs config file not found: {p}")
        try:
            data = tomllib.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError(f"Failed to parse bot-handoffs config {p}: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("Bot handoffs config root must be a TOML table.")

        unknown_top = sorted(set(data.keys()) - _ALLOWED_TOP_KEYS)
        if unknown_top:
            raise ValueError(f"Unknown top-level key(s) in bot-handoffs config: {', '.join(unknown_top)}")

        thresh = data.get("thresholds")
        if thresh is None:
            thresh = {}
        elif not isinstance(thresh, dict):
            raise ValueError("[thresholds] must be a TOML table.")
        unknown_thresh = sorted(set(thresh.keys()) - _ALLOWED_THRESHOLD_KEYS)
        if unknown_thresh:
            hint = ""
            if any(k in ("held_bots", "receiver_order") for k in unknown_thresh):
                hint = " (move held_bots and receiver_order ABOVE [thresholds])"
            raise ValueError(
                f"Unknown or misplaced key(s) under [thresholds]: {', '.join(unknown_thresh)}{hint}"
            )

        pools_raw = data.get("pools")
        if pools_raw is None:
            pools_raw = {}
        elif not isinstance(pools_raw, dict):
            raise ValueError("[pools] must be a TOML table.")

        aliases_raw = data.get("aliases")
        if aliases_raw is None:
            aliases_raw = {}
        elif not isinstance(aliases_raw, dict):
            raise ValueError("[aliases] must be a TOML table.")

        held_raw = data.get("held_bots", [])
        if not isinstance(held_raw, list) or not all(isinstance(x, str) for x in held_raw):
            raise ValueError("held_bots must be a top-level list of bot handle strings.")
        order_raw = data.get("receiver_order", [])
        if not isinstance(order_raw, list) or not all(isinstance(x, str) for x in order_raw):
            raise ValueError("receiver_order must be a top-level list of bot handle strings.")

        return cls(
            trigger_5h_pct=float(thresh.get("trigger_5h_pct", 95.0)),
            trigger_weekly_pct=float(thresh.get("trigger_weekly_pct", 98.0)),
            headroom_5h_pct=float(thresh.get("headroom_5h_pct", 85.0)),
            headroom_weekly_pct=float(thresh.get("headroom_weekly_pct", 90.0)),
            max_moves=int(thresh.get("max_moves", 3)),
            stale_after_seconds=int(thresh.get("stale_after_seconds", 1800)),
            offer_timeout_seconds=int(thresh.get("offer_timeout_seconds", 300)),
            offer_retry_cooldown_seconds=int(thresh.get("offer_retry_cooldown_seconds", 900)),
            runner_live_seconds=int(thresh.get("runner_live_seconds", 180)),
            default_held_bots=frozenset(b.strip() for b in held_raw if b.strip()),
            receiver_order=tuple(b.strip() for b in order_raw if b.strip()),
            bot_pools={str(k).strip(): str(v).strip() for k, v in pools_raw.items() if str(k).strip() and str(v).strip()},
            aliases={str(k).strip(): str(v).strip() for k, v in aliases_raw.items() if str(k).strip() and str(v).strip()},
            config_error="",
        )

    @classmethod
    def load_safe(cls, path: Path | str | None) -> "HandoffConfig":
        """Fail-closed config loader: missing or broken config disables handoffs and records why."""
        if not path:
            return cls(
                config_error="HOMEBASE_BOT_HANDOFFS_CONFIG is not set; automatic bot handoffs are disabled (fail-closed)."
            )
        try:
            return cls.from_toml(path)
        except Exception as exc:
            return cls(config_error=f"Automatic bot handoffs disabled (fail-closed): {exc}")


def live_commits() -> dict[str, str]:
    """{repo: commit} of the release running now, from the plugin that knows it. Empty when nothing does."""
    from homebase import plugins
    read = plugins.active().live_commits
    try:
        found = read() if read else {}
    except Exception as exc:
        log.warning("live commits could not be read: %s", type(exc).__name__)
        return {}
    return {k: v for k, v in found.items() if isinstance(k, str) and isinstance(v, str)}


def _summary_row(row) -> dict:
    """Serialize a bot_handoffs row WITHOUT raw patch_text or bundle_b64 (flags & sizes only)."""
    d = dict(row)
    patch = d.pop("patch_text", "") or ""
    bundle = d.pop("bundle_b64", "") or ""
    d["has_patch"] = bool(patch)
    d["patch_bytes"] = len(patch.encode("utf-8")) if patch else 0
    d["has_bundle"] = bool(bundle)
    d["bundle_bytes"] = (len(bundle) * 3) // 4 if bundle else 0
    return d


class BotHandoffStore:
    def __init__(self, db: Database, config: HandoffConfig | None = None, *, work_root: Path | None = None) -> None:
        """WORK_ROOT: the folder with the repos this hub can see, for comparing handed-off commits with main."""
        self.db = db
        self.cfg = config or HandoffConfig()
        self.work_root = work_root

    def seed_default_holds(self) -> None:
        """Seed default holds from config ONCE at startup (never overwrites existing owner choices)."""
        if not self.cfg.default_held_bots:
            return
        ts = iso(now())
        with self.db.transaction() as conn:
            for handle in sorted(self.cfg.default_held_bots):
                conn.execute(
                    "INSERT OR IGNORE INTO bot_holds(bot_handle, held, reason, updated_at) VALUES(?, 1, ?, ?)",
                    (handle, "default hold (config)", ts),
                )

    def canonical_bot(self, name: str, *, conn=None) -> str:
        """Resolve an MCP profile name or handle to its canonical bot handle in one place."""
        key = (name or "").strip()
        if not key:
            return ""
        if conn is not None:
            row = conn.execute(
                "SELECT handle FROM bot_profiles WHERE profile = ? OR handle = ? LIMIT 1",
                (key, key),
            ).fetchone()
        else:
            with self.db.connect() as c:
                row = c.execute(
                    "SELECT handle FROM bot_profiles WHERE profile = ? OR handle = ? LIMIT 1",
                    (key, key),
                ).fetchone()
        if row and row["handle"]:
            resolved = str(row["handle"])
            return self.cfg.aliases.get(resolved, resolved)
        return self.cfg.aliases.get(key, key)

    def profile_for(self, bot_handle: str, *, conn=None) -> str:
        """Resolve a canonical bot handle to its enrolled MCP/mailbox profile name."""
        key = self.canonical_bot(bot_handle, conn=conn)
        if conn is not None:
            row = conn.execute(
                "SELECT profile FROM bot_profiles WHERE handle = ? OR profile = ? LIMIT 1",
                (key, key),
            ).fetchone()
        else:
            with self.db.connect() as c:
                row = c.execute(
                    "SELECT profile FROM bot_profiles WHERE handle = ? OR profile = ? LIMIT 1",
                    (key, key),
                ).fetchone()
        if row and row["profile"]:
            return str(row["profile"])
        for prof, hdl in self.cfg.aliases.items():
            if hdl == key:
                return prof
        return key

    def bot_identities(self, name: str, *, conn=None) -> tuple[str, ...]:
        """Return deduplicated (canonical_handle, profile_name) pair for matching external tables."""
        hdl = self.canonical_bot(name, conn=conn)
        prof = self.profile_for(hdl, conn=conn)
        return (hdl,) if hdl == prof else (hdl, prof)

    def _infer_adapter(self, name: str) -> str:
        low = (name or "").lower()
        for key in ("claude", "codex", "antigravity", "grok"):
            if key in low:
                return key
        return "local"

    def _ensure_adopted_profile(self, conn, bot_name: str, *, role: str = "bot") -> str:
        """Ensure a known mcp_agents bot has an adopted bot_profiles row for channel FKs.

        Never creates an mcp_agents row or invents a profile for an unknown handle.
        """
        hdl = self.canonical_bot(bot_name, conn=conn)
        prof = self.profile_for(hdl, conn=conn)
        row = conn.execute(
            "SELECT profile FROM bot_profiles WHERE profile = ? OR handle = ? OR profile = ? OR handle = ? LIMIT 1",
            (prof, hdl, hdl, prof),
        ).fetchone()
        if row and row["profile"]:
            return str(row["profile"])
        agent_row = conn.execute(
            "SELECT name FROM mcp_agents WHERE name = ? LIMIT 1", (prof,)
        ).fetchone()
        if not agent_row and hdl != prof:
            agent_row = conn.execute(
                "SELECT name FROM mcp_agents WHERE name = ? LIMIT 1", (hdl,)
            ).fetchone()
        if not agent_row:
            raise HandoffWorkError(f"Unknown {role} bot handle: {bot_name}")
        agent_name = str(agent_row["name"])
        taken = conn.execute(
            "SELECT 1 FROM bot_profiles WHERE handle = ? LIMIT 1", (hdl,)
        ).fetchone()
        chosen_handle = agent_name if taken else hdl
        conn.execute(
            "INSERT OR IGNORE INTO bot_profiles(profile, handle, adapter, purpose, mode, uid, adopted) "
            "VALUES(?, ?, ?, '', 'always-on', NULL, 1)",
            (agent_name, chosen_handle, self._infer_adapter(agent_name)),
        )
        return agent_name

    def ensure_adopted_profiles(self) -> list[str]:
        """At hub startup, ensure configured local bots in mcp_agents have adopted bot_profiles rows.

        Idempotent (safe to run multiple times). Only inserts adopted=1, uid=NULL rows for bots
        that already exist in mcp_agents; never modifies bot_enrollments or bot_senders.
        """
        candidates: list[str] = []
        for name in (
            *self.cfg.receiver_order,
            *self.cfg.bot_pools.keys(),
            *self.cfg.aliases.values(),
            *self.cfg.default_held_bots,
        ):
            if name and name not in candidates:
                candidates.append(name)
        ensured: list[str] = []
        with self.db.transaction() as conn:
            for name in candidates:
                try:
                    prof = self._ensure_adopted_profile(conn, name, role="configured")
                    if prof not in ensured:
                        ensured.append(prof)
                except HandoffWorkError:
                    continue
        return ensured

    def pool_for(self, bot_handle: str, *, cli: str = "", login: str = "") -> str:
        """Map a bot to its shared usage pool.

        1. Explicit mapping in config ([pools]).
        2. Dynamic CLI + login mapping (e.g. Bots-page-created bots sharing a login).
        3. Otherwise a pool of its own under UNKNOWN_ACCOUNT: its usage is read, but it is never selected as a receiver.
        """
        bot_handle = self.canonical_bot(bot_handle)
        if bot_handle in self.cfg.bot_pools:
            return self.cfg.bot_pools[bot_handle]
        if cli and login:
            return f"{cli.strip().lower()}:{login.strip().lower()}"
        return f"{UNKNOWN_ACCOUNT}: {bot_handle}"

    @staticmethod
    def no_account(pool: str) -> bool:
        """True for the pool of a bot that isn't in [pools]: nobody can tell who shares its usage."""
        return pool.startswith(UNKNOWN_ACCOUNT)

    # ---- Runtime off switch (no deploy needed) ----

    def is_enabled(self) -> bool:
        if self.cfg.config_error:
            return False
        with self.db.connect() as conn:
            row = conn.execute("SELECT value FROM bot_handoff_settings WHERE key='enabled'").fetchone()
        return (row["value"] if row else "1") == "1"

    def set_enabled(self, enabled: bool, *, actor: str = "owner") -> bool:
        if enabled and self.cfg.config_error:
            raise HandoffWorkError(self.cfg.config_error)
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO bot_handoff_settings(key, value) VALUES('enabled', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                ("1" if enabled else "0",),
            )
        return self.is_enabled()

    # ---- Per-bot hold switch ----

    def is_held(self, bot_handle: str) -> bool:
        bot_handle = self.canonical_bot(bot_handle)
        with self.db.connect() as conn:
            names = self.bot_identities(bot_handle, conn=conn)  # a hold may be stored under the profile name
            rows = {r["bot_handle"]: r["held"] for r in conn.execute(
                f"SELECT bot_handle, held FROM bot_holds WHERE bot_handle IN ({','.join('?' * len(names))})", names)}
        for name in names:
            if name in rows:
                return bool(rows[name])
        return any(name in self.cfg.default_held_bots for name in names)

    def set_held(self, bot_handle: str, held: bool, *, reason: str = "") -> dict:
        bot_handle = self.canonical_bot(bot_handle)
        ts = iso(now())
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO bot_holds(bot_handle, held, reason, updated_at) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(bot_handle) DO UPDATE SET held=excluded.held, reason=excluded.reason, updated_at=excluded.updated_at",
                (bot_handle, 1 if held else 0, (reason or "").strip()[:200], ts),
            )
        return {"bot_handle": bot_handle, "held": bool(held), "reason": (reason or "").strip()[:200], "updated_at": ts}

    def list_holds(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for h in sorted(self.cfg.default_held_bots):
            out[h] = {"held": True, "reason": "default hold (config)", "updated_at": ""}
        with self.db.connect() as conn:
            for r in conn.execute("SELECT bot_handle, held, reason, updated_at FROM bot_holds"):
                key = self.canonical_bot(r["bot_handle"], conn=conn)
                out[key] = {"held": bool(r["held"]), "reason": r["reason"], "updated_at": r["updated_at"]}
        return out

    def can_prompt_bot(self, bot_handle: str) -> bool:
        """True if the runner/hub may send a wake or wrap-up prompt to this bot."""
        return not self.is_held(bot_handle)

    def is_wake_held(
        self, bot_handle: str, work_id: int | None = None, *, thread_id: str | None = None
    ) -> bool:
        """True ONLY for a specific handed-off job/thread whose wake is held in this window.

        Never silences a bot globally for unrelated jobs or board mentions.
        """
        bot_handle = self.canonical_bot(bot_handle)
        with self.db.connect() as conn:
            if work_id is not None:
                row = conn.execute(
                    "SELECT 1 FROM bot_handoffs WHERE from_bot=? AND work_id=? AND wake_held=1 "
                    "AND status IN ('offered','waiting','accepted','done') LIMIT 1",
                    (bot_handle, work_id),
                ).fetchone()
                return row is not None
            if thread_id:
                row = conn.execute(
                    "SELECT 1 FROM bot_handoffs WHERE from_bot=? AND thread_id=? AND wake_held=1 "
                    "AND status IN ('offered','waiting','accepted') LIMIT 1",
                    (bot_handle, str(thread_id)),
                ).fetchone()
                return row is not None
        return False

    def held_wake_targets(self, bot_handle: str) -> dict:
        """Return the specific handed-off work_ids and board thread_ids whose wakes are held for bot_handle."""
        bot_handle = self.canonical_bot(bot_handle)
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT work_id, thread_id FROM bot_handoffs "
                "WHERE from_bot=? AND wake_held=1 AND status IN ('offered','waiting','accepted')",
                (bot_handle,),
            ).fetchall()
        work_ids = sorted({int(r["work_id"]) for r in rows})
        threads: list[int | str] = []
        for r in rows:
            raw_t = (r["thread_id"] or "").strip().lstrip("#")
            if not raw_t:
                continue
            try:
                threads.append(int(raw_t))
            except ValueError:
                threads.append(raw_t)
        return {"work_ids": work_ids, "threads": threads}

    # ---- Usage pool tracking, baseline guard, second-check, and window marks ----

    def _pool_stale(self, updated_at: str, now_dt: datetime) -> bool:
        try:
            dt = parse_iso(updated_at)
        except Exception:
            return True
        return (now_dt - dt).total_seconds() > self.cfg.stale_after_seconds

    def record_usage(
        self,
        bot_handle: str,
        reading: UsageReading,
        *,
        cli: str = "",
        login: str = "",
        is_idle: bool = True,
        artifact_dir: str = "",
        now_dt: datetime | None = None,
    ) -> dict:
        """Record a usage reading and evaluate whether this bot/pool should trigger a handoff.

        Items 1 & 2:
        - An unknown / can't-read reading NEVER overwrites a previous good ('ok') reading,
          and NEVER resets window_id, wake_held, or fired marks.
        - On an unknown tick, we only refresh is_idle (and artifact_dir if provided).
        """
        dt = now_dt or now()
        ts = iso(dt)
        bot_handle = self.canonical_bot(bot_handle)
        pool = self.pool_for(bot_handle, cli=cli or reading.cli, login=login)
        idle_int = 1 if is_idle else 0

        with self.db.connect() as conn:
            prev = conn.execute("SELECT * FROM bot_usage_pools WHERE pool=?", (pool,)).fetchone()

        baseline_est = int(prev["baseline_established"]) if prev else 0
        prev_pending_2nd = int(prev["pending_second_check"]) if prev else 0
        prev_window_id = (prev["window_id"] or "") if prev else ""
        prev_reset_ts = prev["window_reset_ts"] if prev else None
        prev_precision = float(prev["window_precision_sec"] or 0.0) if prev else 0.0
        prev_art_dir = (prev["artifact_dir"] or "") if prev else ""
        eff_art_dir = (artifact_dir or "").strip() or prev_art_dir

        # Handle Grok 503/529 second-check state machine
        confirmed_cutoff = reading.cutoff
        pending_2nd = 0
        if reading.needs_second_check:
            if prev_pending_2nd:
                confirmed_cutoff = True
                pending_2nd = 0
            else:
                pending_2nd = 1
        elif reading.status == "ok" and not reading.cutoff:
            pending_2nd = 0
        else:
            pending_2nd = prev_pending_2nd

        is_ok = reading.status == "ok" or confirmed_cutoff

        # Items 1 & 2: Unknown / non-ok reading (including 1st unconfirmed 503) MUST NOT overwrite
        # a known 'ok' pool reading or reset its window_id / wake_held / fired marks!
        if not is_ok:
            with self.db.transaction() as conn:
                # Item 4: keep is_idle & artifact_dir per bot in bot_runner_state (never shared across pool!)
                conn.execute(
                    """INSERT INTO bot_runner_state(bot_handle, is_idle, artifact_dir, updated_at)
                       VALUES(?,?,?,?)
                       ON CONFLICT(bot_handle) DO UPDATE SET
                           is_idle=excluded.is_idle,
                           artifact_dir=CASE WHEN excluded.artifact_dir != '' THEN excluded.artifact_dir ELSE bot_runner_state.artifact_dir END,
                           updated_at=excluded.updated_at""",
                    (bot_handle, idle_int, (artifact_dir or "").strip(), ts),
                )
                if prev and prev["status"] == "ok":
                    conn.execute(
                        "UPDATE bot_usage_pools SET pending_second_check=? WHERE pool=?",
                        (pending_2nd, pool),
                    )
                else:
                    conn.execute(
                        """INSERT INTO bot_usage_pools(
                            pool, bot_handle, cli, model_group, pct_5h, reset_5h, pct_weekly, reset_weekly,
                            status, status_note, baseline_established, pending_second_check,
                            window_id, window_reset_ts, window_precision_sec, updated_at
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(pool) DO UPDATE SET
                            bot_handle=excluded.bot_handle, cli=excluded.cli, model_group=excluded.model_group,
                            status=excluded.status, status_note=excluded.status_note,
                            pending_second_check=excluded.pending_second_check,
                            updated_at=excluded.updated_at""",
                        (
                            pool, bot_handle, reading.cli, reading.model_group,
                            None, "", None, "",
                            reading.status, reading.status_note, baseline_est, pending_2nd,
                            prev_window_id, prev_reset_ts, prev_precision, ts,
                        ),
                    )
            with self.db.connect() as conn:
                unk_already_fired = (
                    bool(prev_window_id)
                    and conn.execute(
                        "SELECT 1 FROM bot_usage_fired WHERE pool=? AND window_id=? AND bot_handle=?",
                        (pool, prev_window_id, bot_handle),
                    ).fetchone()
                    is not None
                )
            return {
                "pool": pool,
                "bot_handle": bot_handle,
                "window_id": prev_window_id,
                "reason": "",
                "cutoff": False,
                "needs_second_check": bool(pending_2nd),
                "first_start_suppressed": False,
                "already_fired": unk_already_fired,
                "should_trigger": False,
                "window_reset_occurred": False,
            }

        raw_sig = f"{reading.cli}|{reading.pct_5h}|{reading.reset_5h or ''}|{reading.pct_weekly}|{reading.reset_weekly or ''}"
        prev_sig = (prev["last_raw_sig"] if prev and "last_raw_sig" in prev.keys() else "") or ""
        reading_unchanged = bool(prev and is_ok and not confirmed_cutoff and raw_sig and prev_sig == raw_sig)

        # Stored absolute reset times. While the reading is unchanged (idle screen that does not
        # redraw, or status_line.json that Claude has not rewritten), keep the stored times instead
        # of re-adding a countdown to "now". A changed reading recomputes them from its own text.
        from homebase.bot_usage import parse_reset_estimate

        def _col(row, name):
            return row[name] if row is not None and name in row.keys() else None

        prev_r5_ts = _col(prev, "reset_5h_ts")
        prev_rw_ts = _col(prev, "reset_weekly_ts")
        if prev is not None and prev_r5_ts is None and (prev["reset_5h"] or "") and prev_reset_ts is not None:
            # Rows written before reset_5h_ts existed: the stored window reset came from the 5h text.
            prev_r5_ts = prev_reset_ts
        if reading_unchanged:
            cur_r5_ts, cur_rw_ts = prev_r5_ts, prev_rw_ts
            if cur_rw_ts is None and (reading.reset_weekly or ""):
                cur_rw_ts, _ = parse_reset_estimate(reading.reset_weekly, dt)
        else:
            cur_r5_ts = parse_reset_estimate(reading.reset_5h, dt)[0] if (reading.reset_5h or "") else None
            cur_rw_ts = parse_reset_estimate(reading.reset_weekly, dt)[0] if (reading.reset_weekly or "") else None
            if cur_r5_ts is None and confirmed_cutoff and prev_r5_ts is not None and dt.timestamp() < prev_r5_ts:
                cur_r5_ts = prev_r5_ts

        prev_note = (prev["status_note"] or "") if prev else ""
        already_frozen = prev_note in ("frozen_after_reset", "stale_after_reset")
        frozen_now = bool(
            reading_unchanged
            and cur_r5_ts is not None
            and dt.timestamp() >= float(cur_r5_ts)
            and (prev["status"] == "ok" or already_frozen)
        )
        if frozen_now:
            # The stored 5-hour reset passed and nothing newer was drawn: the 5-hour part counts as
            # reset. The weekly part keeps its last value while its own window is open, and counts as
            # reset too once its stored reset has passed. Never starts a handoff (trigger stays off).
            entering = not already_frozen
            waiting_ids: list[tuple[int, str]] = []
            with self.db.transaction() as conn:
                conn.execute(
                    """INSERT INTO bot_runner_state(bot_handle, is_idle, artifact_dir, updated_at)
                       VALUES(?,?,?,?)
                       ON CONFLICT(bot_handle) DO UPDATE SET
                           is_idle=excluded.is_idle,
                           artifact_dir=CASE WHEN excluded.artifact_dir != '' THEN excluded.artifact_dir ELSE bot_runner_state.artifact_dir END,
                           updated_at=excluded.updated_at""",
                    (bot_handle, idle_int, (artifact_dir or "").strip(), ts),
                )
                conn.execute(
                    """UPDATE bot_usage_pools
                       SET status='ok', status_note='frozen_after_reset', last_raw_sig=?,
                           reset_5h_ts=?, reset_weekly_ts=?, updated_at=?
                       WHERE pool=?""",
                    (raw_sig, cur_r5_ts, cur_rw_ts, ts, pool),
                )
                # Only give the job back (and release the hold) if the weekly part also has room.
                # A bot full for the week stays held and waiting; try_auto_assign reclaims it once
                # the weekly reset passes (_frozen_receiver_ok then becomes true).
                weekly_ok = True
                if entering:
                    prow_now = conn.execute("SELECT * FROM bot_usage_pools WHERE pool=?", (pool,)).fetchone()
                    weekly_ok = self._frozen_receiver_ok(prow_now, dt) if prow_now is not None else True
                if entering and weekly_ok:
                    conn.execute(
                        "UPDATE bot_handoffs SET wake_held=0, updated_at=? WHERE pool=? AND wake_held=1",
                        (ts, pool),
                    )
                    if weekly_ok:
                        wrows = conn.execute(
                            "SELECT id, from_bot FROM bot_handoffs WHERE pool=? AND status='waiting' AND is_drill=0",
                            (pool,),
                        ).fetchall()
                        waiting_ids = [(int(r["id"]), str(r["from_bot"])) for r in wrows]
            for whid, wbot in waiting_ids:
                try:
                    self.reclaim_handoff(whid, wbot, now_dt=dt, allow_stale_after_reset=True)
                except HandoffWorkError:
                    pass
            return {
                "pool": pool,
                "bot_handle": bot_handle,
                "window_id": prev_window_id,
                "reason": "",
                "cutoff": False,
                "needs_second_check": False,
                "first_start_suppressed": False,
                "already_fired": False,
                "should_trigger": False,
                "window_reset_occurred": entering,
            }

        prev_p5 = prev["pct_5h"] if prev else None
        prev_p7 = prev["pct_weekly"] if prev else None
        if confirmed_cutoff and reading.status == "ok" and (reading.pct_5h is not None or reading.pct_weekly is not None):
            from homebase.bot_usage import _fresh_reading_under_limit
            if _fresh_reading_under_limit(
                reading.pct_5h,
                reading.pct_weekly,
                headroom_5h=self.cfg.headroom_5h_pct,
                headroom_weekly=self.cfg.headroom_weekly_pct,
                prev_pct_5h=prev_p5,
                prev_pct_weekly=prev_p7,
            ):
                confirmed_cutoff = False
                pending_2nd = 0

        above_5h = reading.pct_5h is not None and reading.pct_5h >= self.cfg.trigger_5h_pct
        above_7d = reading.pct_weekly is not None and reading.pct_weekly >= self.cfg.trigger_weekly_pct
        over_threshold = above_5h or above_7d or confirmed_cutoff

        below_reset_floor = (
            reading.status == "ok"
            and not confirmed_cutoff
            and (reading.pct_5h is None or reading.pct_5h < self.cfg.headroom_5h_pct)
            and (reading.pct_weekly is None or reading.pct_weekly < self.cfg.headroom_weekly_pct)
            and (reading.pct_5h is not None or reading.pct_weekly is not None)
        )

        # Compute precision-aware canonical window_id (no 15-min bucket edge double-fires)
        if confirmed_cutoff:
            reset_src = reading.reset_5h or reading.reset_weekly
            reason = f"cutoff:{reading.status_note or 'rate_limit'}"
        elif above_7d and not above_5h:
            reset_src = reading.reset_weekly
            reason = f"weekly_limit_{reading.pct_weekly:.0f}%"
        elif above_5h:
            reset_src = reading.reset_5h
            reason = f"5h_limit_{reading.pct_5h:.0f}%"
        else:
            reset_src = reading.reset_5h or reading.reset_weekly
            reason = ""

        if (
            (reading_unchanged and prev["status"] == "ok" and prev_window_id and prev_reset_ts is not None and dt.timestamp() < prev_reset_ts)
            or (confirmed_cutoff and not reset_src and prev_window_id and prev_reset_ts is not None and dt.timestamp() < prev_reset_ts)
        ):
            window_id, win_reset_ts, win_prec = prev_window_id, prev_reset_ts, prev_precision
        else:
            window_id, win_reset_ts, win_prec = resolve_window_id(
                reset_src,
                dt,
                prev_window_id=prev_window_id,
                prev_reset_ts=prev_reset_ts,
                prev_precision=prev_precision,
                below_reset_floor=below_reset_floor,
            )
        window_reset_occurred = bool(prev_window_id and window_id != prev_window_id) or (
            below_reset_floor and bool(prev_window_id)
        )

        first_start_suppressed = False
        new_baseline_est = baseline_est
        if is_ok and baseline_est == 0:
            new_baseline_est = 1
            if over_threshold and not confirmed_cutoff:
                first_start_suppressed = True

        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO bot_runner_state(bot_handle, is_idle, artifact_dir, updated_at)
                   VALUES(?,?,?,?)
                   ON CONFLICT(bot_handle) DO UPDATE SET
                       is_idle=excluded.is_idle,
                       artifact_dir=CASE WHEN excluded.artifact_dir != '' THEN excluded.artifact_dir ELSE bot_runner_state.artifact_dir END,
                       updated_at=excluded.updated_at""",
                (bot_handle, idle_int, (artifact_dir or "").strip(), ts),
            )
            conn.execute(
                """INSERT INTO bot_usage_pools(
                    pool, bot_handle, cli, model_group, pct_5h, reset_5h, pct_weekly, reset_weekly,
                    status, status_note, baseline_established, pending_second_check,
                    window_id, window_reset_ts, window_precision_sec, last_raw_sig, reset_5h_ts, reset_weekly_ts, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(pool) DO UPDATE SET
                    bot_handle=excluded.bot_handle, cli=excluded.cli, model_group=excluded.model_group,
                    pct_5h=excluded.pct_5h, reset_5h=excluded.reset_5h,
                    pct_weekly=excluded.pct_weekly, reset_weekly=excluded.reset_weekly,
                    status=excluded.status, status_note=excluded.status_note,
                    baseline_established=excluded.baseline_established,
                    pending_second_check=excluded.pending_second_check,
                    window_id=excluded.window_id,
                    window_reset_ts=excluded.window_reset_ts,
                    window_precision_sec=excluded.window_precision_sec,
                    last_raw_sig=excluded.last_raw_sig,
                    reset_5h_ts=excluded.reset_5h_ts,
                    reset_weekly_ts=excluded.reset_weekly_ts,
                    updated_at=excluded.updated_at""",
                (
                    pool, bot_handle, reading.cli, reading.model_group,
                    reading.pct_5h, reading.reset_5h, reading.pct_weekly, reading.reset_weekly,
                    reading.status, reading.status_note, new_baseline_est, pending_2nd,
                    window_id, win_reset_ts, win_prec, raw_sig, cur_r5_ts, cur_rw_ts, ts,
                ),
            )
            if window_reset_occurred:
                conn.execute(
                    "UPDATE bot_handoffs SET wake_held=0, updated_at=? "
                    "WHERE pool=? AND wake_held=1 AND window_id!=?",
                    (ts, pool, window_id),
                )
            if first_start_suppressed and window_id:
                conn.execute(
                    "INSERT OR IGNORE INTO bot_usage_fired(pool, window_id, bot_handle, fired_at) VALUES(?,?,?,?)",
                    (pool, window_id, bot_handle, ts),
                )
            already_fired = (
                bool(window_id)
                and conn.execute(
                    "SELECT 1 FROM bot_usage_fired WHERE pool=? AND window_id=? AND bot_handle=?",
                    (pool, window_id, bot_handle),
                ).fetchone()
                is not None
            )

        should_trigger = (
            self.is_enabled()
            and over_threshold
            and not first_start_suppressed
            and not already_fired
        )

        # An offered receiver that turns out to be full: a cutoff (failed turn at its limit) or a
        # real, newer reading at/over headroom. Move that offer on to the next receiver.
        real_over = (
            reading.status == "ok"
            and not reading_unchanged
            and (
                (reading.pct_5h is not None and reading.pct_5h >= self.cfg.headroom_5h_pct)
                or (reading.pct_weekly is not None and reading.pct_weekly >= self.cfg.headroom_weekly_pct)
            )
        )
        if confirmed_cutoff or real_over:
            self.move_offers_from_full_receiver(bot_handle, now_dt=dt)

        return {
            "pool": pool,
            "bot_handle": bot_handle,
            "window_id": window_id,
            "reason": reason,
            "cutoff": confirmed_cutoff,
            "needs_second_check": bool(pending_2nd),
            "first_start_suppressed": first_start_suppressed,
            "already_fired": already_fired,
            "should_trigger": should_trigger,
            "window_reset_occurred": window_reset_occurred,
        }

    def mark_window_fired(
        self, pool: str, window_id: str, bot_handle: str = "", *, now_dt: datetime | None = None
    ) -> None:
        if not window_id:
            return
        ts = iso(now_dt or now())
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO bot_usage_fired(pool, window_id, bot_handle, fired_at) VALUES(?,?,?,?)",
                (pool, window_id, bot_handle, ts),
            )

    def was_wrapup_sent(self, pool: str, window_id: str, bot_handle: str) -> bool:
        """Persisted across runner restarts so at most one wrap-up prompt is sent per (pool, window, bot)."""
        if not window_id:
            return False
        with self.db.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM bot_wrapup_sent WHERE pool=? AND window_id=? AND bot_handle=?",
                (pool, window_id, bot_handle),
            ).fetchone()
        return row is not None

    def mark_wrapup_sent(
        self, pool: str, window_id: str, bot_handle: str, *, now_dt: datetime | None = None
    ) -> None:
        if not window_id:
            return
        ts = iso(now_dt or now())
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO bot_wrapup_sent(pool, window_id, bot_handle, sent_at) VALUES(?,?,?,?)",
                (pool, window_id, bot_handle, ts),
            )

    def _frozen_after_reset(self, row) -> bool:
        return bool(row is not None and row["status"] == "ok" and (row["status_note"] or "") in ("frozen_after_reset", "stale_after_reset"))

    def _frozen_receiver_ok(self, row, now_dt: datetime) -> bool:
        """Frozen screen past its stored 5h reset: 5h counts as reset; weekly judged by its last value
        while its own window is open, and as reset once its stored reset has passed."""
        rw_ts = row["reset_weekly_ts"] if "reset_weekly_ts" in row.keys() else None
        if rw_ts is not None and now_dt.timestamp() >= float(rw_ts):
            return True
        p7 = row["pct_weekly"]
        return p7 is None or p7 < self.cfg.headroom_weekly_pct

    def has_headroom(self, bot_handle: str, *, now_dt: datetime | None = None) -> bool:
        """True ONLY when bot's own or shared reading has status=='ok', fresh, and below headroom caps."""
        pool = self.pool_for(bot_handle)
        dt = now_dt or now()
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM bot_usage_pools WHERE pool=?", (pool,)).fetchone()
        if not row or row["status"] != "ok" or self._pool_stale(row["updated_at"], dt):
            return False
        if self._frozen_after_reset(row):
            return self._frozen_receiver_ok(row, dt)
        p5, p7 = row["pct_5h"], row["pct_weekly"]
        if p5 is None and p7 is None:
            return False
        if p5 is not None and p5 >= self.cfg.headroom_5h_pct:
            return False
        if p7 is not None and p7 >= self.cfg.headroom_weekly_pct:
            return False
        return True

    def _runner_live(self, bot_handle: str, runner_rows: dict, now_dt: datetime) -> bool:
        """True if this bot's own runner ticked within cfg.runner_live_seconds."""
        seen = runner_rows.get(bot_handle)
        if not seen:
            return False
        try:
            dt = parse_iso(seen)
        except Exception:
            return False
        return (now_dt - dt).total_seconds() <= self.cfg.runner_live_seconds

    def pick_receiver(self, from_bot: str, *, exclude: set[str] | frozenset[str] = frozenset(), only: str = "", now_dt: datetime | None = None) -> str | None:
        """Pick an unheld receiver on a DIFFERENT known pool with the most headroom (config order tie-break).
        ONLY: look at this bot alone."""
        dt = now_dt or now()
        from_bot = self.canonical_bot(from_bot)
        from_pool = self.pool_for(from_bot)
        candidates: list[tuple[float, int, str]] = []

        known: list[str] = list(self.cfg.receiver_order)
        for b in self.cfg.bot_pools:
            if b not in known:
                known.append(b)
        from homebase import channels
        with self.db.connect() as conn:
            pool_rows = {r["pool"]: r for r in conn.execute("SELECT * FROM bot_usage_pools")}
            states = conn.execute("SELECT bot_handle, updated_at, delivery_blocked FROM bot_runner_state").fetchall()
            runner_rows = {r["bot_handle"]: r["updated_at"] for r in states}
            blocked = {r["bot_handle"] for r in states if r["delivery_blocked"]}  # nothing can be typed there now
            held_pools = {r["pool"] for r in conn.execute(
                "SELECT DISTINCT pool FROM bot_handoffs WHERE wake_held=1 AND is_drill=0 "
                "AND status IN ('offered','waiting','accepted')")}  # they handed work off at their own limit
            for r in pool_rows.values():
                if r["bot_handle"] not in known:
                    known.append(r["bot_handle"])
            has_pauses_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_pauses'"
            ).fetchone() is not None
            paused_bots = {r[0] for r in conn.execute("SELECT target FROM channel_pauses")} if has_pauses_tbl else set()

        for bot in [only] if only else known:
            if bot == from_bot or bot in exclude or bot in paused_bots or self.profile_for(bot) in paused_bots or self.is_held(bot):
                continue
            if not self._runner_live(bot, runner_rows, dt):
                continue
            pool = self.pool_for(bot)
            if self.no_account(pool) or pool == from_pool or pool in held_pools or bot in blocked:
                continue
            row = pool_rows.get(pool)
            if not row or row["status"] != "ok" or self._pool_stale(row["updated_at"], dt):
                continue
            frozen = self._frozen_after_reset(row)
            p5, p7 = row["pct_5h"], row["pct_weekly"]
            if frozen:
                if not self._frozen_receiver_ok(row, dt):
                    continue
                rooms = []
                rw_ts = row["reset_weekly_ts"] if "reset_weekly_ts" in row.keys() else None
                weekly_reset = rw_ts is not None and dt.timestamp() >= float(rw_ts)
                if p7 is not None and not weekly_reset:
                    rooms.append(100.0 - p7)
                room = min(rooms) if rooms else 100.0
            else:
                if p5 is None and p7 is None:
                    continue
                if p5 is not None and p5 >= self.cfg.headroom_5h_pct:
                    continue
                if p7 is not None and p7 >= self.cfg.headroom_weekly_pct:
                    continue
                rooms = []
                if p5 is not None:
                    rooms.append(100.0 - p5)
                if p7 is not None:
                    rooms.append(100.0 - p7)
                room = min(rooms) if rooms else 0.0
            tie = self.cfg.receiver_order.index(bot) if bot in self.cfg.receiver_order else 999
            candidates.append((1 if frozen else 0, -room, tie, bot))

        if not candidates:
            return None
        candidates.sort()
        return candidates[0][3]

    def list_pools(self, *, now_dt: datetime | None = None) -> list[dict]:
        dt = now_dt or now()
        out = []
        with self.db.connect() as conn:
            for r in conn.execute("SELECT * FROM bot_usage_pools ORDER BY pool"):
                d = dict(r)
                d["stale"] = self._pool_stale(r["updated_at"], dt)
                if d["stale"] or d["status"] == "unknown":
                    d["status"] = CANT_READ_LIMIT
                out.append(d)
        return out

    # ---- Live handoff drafts ----

    def update_draft(
        self,
        bot_handle: str,
        *,
        work_id: int,
        repo: str | None = None,
        branch: str | None = None,
        goal: str | None = None,
        state_text: str | None = None,
        next_step: str | None = None,
        limits_text: str | None = None,
        provenance: str | None = None,
        worktree: str | None = None,
        worked_in_window: bool = True,
    ) -> dict:
        bot_handle = self.canonical_bot(bot_handle)
        for field_name, val in (
            ("goal", goal),
            ("state_text", state_text),
            ("next_step", next_step),
            ("limits_text", limits_text),
            ("provenance", provenance),
        ):
            if val is not None:
                prob = check_text_and_plugins(field_name, val)
                if prob:
                    raise HandoffWorkError(f"Refused: {prob}.")
        ts = iso(now())
        with self.db.transaction() as conn:
            prev = conn.execute(
                "SELECT * FROM bot_handoff_drafts WHERE bot_handle=? AND work_id=?",
                (bot_handle, work_id),
            ).fetchone()
            final_repo = (repo if repo is not None else (prev["repo"] if prev else "")).strip()
            final_branch = (branch if branch is not None else (prev["branch"] if prev else "")).strip()
            final_goal = (goal if goal is not None else (prev["goal"] if prev else "")).strip()[:400]
            final_state = (state_text if state_text is not None else (prev["state_text"] if prev else "")).strip()[:4000]
            final_next = (next_step if next_step is not None else (prev["next_step"] if prev else "")).strip()[:2000]
            final_limits = (limits_text if limits_text is not None else (prev["limits_text"] if prev else "")).strip()[:2000]
            final_prov = (provenance if provenance is not None else (prev["provenance"] if prev else "")).strip()[:400]
            final_wt = (worktree if worktree is not None else (prev["worktree"] if prev else "")).strip()[:400]
            conn.execute(
                """INSERT INTO bot_handoff_drafts(
                    bot_handle, work_id, repo, branch, goal, state_text, next_step,
                    limits_text, provenance, worktree, worked_in_window, active, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?)
                ON CONFLICT(bot_handle, work_id) DO UPDATE SET
                    repo=excluded.repo, branch=excluded.branch, goal=excluded.goal,
                    state_text=excluded.state_text, next_step=excluded.next_step,
                    limits_text=excluded.limits_text, provenance=excluded.provenance,
                    worktree=excluded.worktree, worked_in_window=excluded.worked_in_window,
                    active=1, updated_at=excluded.updated_at""",
                (
                    bot_handle, work_id, final_repo, final_branch, final_goal,
                    final_state, final_next, final_limits, final_prov, final_wt,
                    1 if worked_in_window else 0, ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM bot_handoff_drafts WHERE bot_handle=? AND work_id=?",
                (bot_handle, work_id),
            ).fetchone()
        return dict(row)

    def ensure_drafts_from_active_work(
        self,
        bot_handle: str,
        *,
        max_claim_age_seconds: int = 18000,
        now_dt: datetime | None = None,
    ) -> list[dict]:
        """Auto-create live drafts for EVERY fresh active_work claim of bot_handle missing one.

        Old/stale claims (older than max_claim_age_seconds) are ignored so old claims never move.
        """
        bot_handle = self.canonical_bot(bot_handle)
        existing_live = self.list_live_drafts(bot_handle)
        drafted_ids = {int(d["work_id"]) for d in existing_live}
        dt = now_dt or now()
        with self.db.connect() as conn:
            prof = self.profile_for(bot_handle, conn=conn)
            claims = conn.execute(
                "SELECT * FROM active_work WHERE bot IN (?, ?) ORDER BY id", (bot_handle, prof)
            ).fetchall()
        for c in claims:
            wid = int(c["id"])
            if wid in drafted_ids:
                continue
            with self.db.connect() as conn:
                already_open = conn.execute(
                    "SELECT 1 FROM bot_handoffs WHERE work_id=? AND is_drill=0 AND ("
                    "(from_bot=? AND status IN ('offered','waiting','accepted')) OR (to_bot=? AND status='offered')) LIMIT 1",
                    (wid, bot_handle, bot_handle),
                ).fetchone()
            if already_open:
                continue
            try:
                upd = parse_iso(c["updated_at"])
                if (dt - upd).total_seconds() > max_claim_age_seconds:
                    continue
            except Exception:
                continue
            self.update_draft(
                bot_handle,
                work_id=wid,
                repo=c["repo"],
                branch=c["branch"],
                goal=c["goal"] or f"Continue {c['repo']} {c['branch']}",
                state_text="Auto-captured from active_work claim after cutoff/limit.",
                worktree=c["worktree"] or "",
                worked_in_window=True,
            )
        return self.list_live_drafts(bot_handle)

    def clear_draft(self, bot_handle: str, work_id: int) -> None:
        bot_handle = self.canonical_bot(bot_handle)
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE bot_handoff_drafts SET active=0, worked_in_window=0 WHERE bot_handle=? AND work_id=?",
                (bot_handle, work_id),
            )

    def list_live_drafts(self, bot_handle: str) -> list[dict]:
        """Return live drafts whose active_work claim still belongs to bot_handle and has no open handoff."""
        bot_handle = self.canonical_bot(bot_handle)
        with self.db.connect() as conn:
            prof = self.profile_for(bot_handle, conn=conn)
            rows = conn.execute(
                "SELECT d.*, w.base AS base FROM bot_handoff_drafts d "
                "INNER JOIN active_work w ON w.id = d.work_id AND w.bot IN (?, ?) "
                "WHERE d.bot_handle=? AND d.active=1 AND d.worked_in_window=1 "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM bot_handoffs h "
                "  WHERE h.work_id = d.work_id AND h.is_drill = 0 AND ("
                "    (h.from_bot = d.bot_handle AND h.status IN ('offered','waiting','accepted'))"
                "    OR (h.to_bot = d.bot_handle AND h.status = 'offered'))"
                ") ORDER BY d.work_id",
                (bot_handle, prof, bot_handle),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- Handoff publish, mailbox delivery, owner notify, accept, complete, reclaim, escalate ----

    def _job_excludes(self, work_id: int) -> set[str]:
        """Handles that may not take this claim over: nobody checks their own work (jobs.py)."""
        from homebase import jobs
        with self.db.connect() as conn:
            return {self.canonical_bot(p, conn=conn) for p in jobs.handoff_excludes(conn, work_id)}

    def _receiver_for(self, from_bot: str, work_id: int, exclude, now_dt: datetime | None) -> str | None:
        """pick_receiver for a claim. A job's claims stay together: once its step has a new bot, that one is first."""
        from homebase import jobs
        exclude = set(exclude) | self._job_excludes(work_id)
        with self.db.connect() as conn:
            holder = jobs.step_holder(conn, work_id)
            holder = self.canonical_bot(holder, conn=conn) if holder else ""
            if jobs.changing_hands(conn, work_id):
                return None
            exclude |= self._claims_in_the_way(conn, work_id)
            exclude |= {self.canonical_bot(p, conn=conn) for p in jobs.on_other_jobs(conn, work_id)}
        if holder and holder not in exclude and holder != self.canonical_bot(from_bot) and not self.no_account(
                self.pool_for(holder)) and self.has_headroom(holder, now_dt=now_dt):
            return holder
        with self.db.connect() as conn:
            ranked = jobs.handoff_order(conn, work_id)
            ranked = None if ranked is None else [self.canonical_bot(p, conn=conn) for p in ranked]
        if ranked is None:
            return self.pick_receiver(from_bot, exclude=exclude, now_dt=now_dt)
        return next((b for b in ranked if self.pick_receiver(from_bot, exclude=exclude, only=b, now_dt=now_dt)), None)

    def _moving(self, conn, claim, link) -> list:
        """CLAIM and its holder's other claims in the same project, unless they are being handed off on their own."""
        if not link or link["project"] <= 1:
            return [claim]
        return [claim, *conn.execute(
            """SELECT a.* FROM active_work a JOIN talk_work w ON w.work=a.id
               WHERE w.project=? AND a.bot=? AND a.id!=?
                 AND NOT EXISTS (SELECT 1 FROM bot_handoff_drafts d WHERE d.work_id=a.id AND d.active=1
                                 AND d.worked_in_window=1 AND d.bot_handle=?)
                 AND NOT EXISTS (SELECT 1 FROM bot_handoffs h WHERE h.work_id=a.id AND h.is_drill=0
                                 AND h.status IN ('offered','waiting','accepted'))""",
            (link["project"], claim["bot"], claim["id"], self.canonical_bot(claim["bot"], conn=conn))).fetchall()]

    @staticmethod
    def _twins(conn, row) -> list:
        """Other bots' claims on the same repo and branch as ROW, each with same=1 if it is for the same work. A bot
        holds one claim per branch, so only such a twin may be merged with ROW; any other is work of its own."""
        return conn.execute(
            """SELECT o.*, (v.project IS w.project AND (w.project IS NULL OR w.project>1 OR v.chat IS w.chat)) AS same
               FROM active_work o LEFT JOIN talk_work v ON v.work=o.id LEFT JOIN talk_work w ON w.work=?
               WHERE o.repo=? AND o.branch=? AND o.bot!=?""", (row["id"], row["repo"], row["branch"], row["bot"])).fetchall()

    def _claims_in_the_way(self, conn, work_id: int) -> set[str]:
        """Handles that can't get this claim, because they hold one on the same branch for other work."""
        claim = conn.execute("SELECT * FROM active_work WHERE id=?", (work_id,)).fetchone()
        if not claim:
            return set()
        link = conn.execute("SELECT project, chat FROM talk_work WHERE work=?", (work_id,)).fetchone()
        return {self.canonical_bot(t["bot"], conn=conn) for row in self._moving(conn, claim, link)
                for t in self._twins(conn, row) if not t["same"]}

    def _refusal(self, conn, claim, bot: str) -> str:
        """Why BOT can't get CLAIM now, or ''. Whoever moves a claim asks this in the same transaction."""
        from homebase import jobs
        if jobs.changing_hands(conn, claim["id"]):
            return "The owner is giving this work to another bot. Its files are being saved."
        if self.canonical_bot(bot, conn=conn) in self._claims_in_the_way(conn, claim["id"]):
            return f"{bot} already has a claim on {claim['repo']} {claim['branch']} for other work."
        if self.profile_for(bot, conn=conn) in jobs.on_other_jobs(conn, claim["id"]):
            return f"{bot} is on another job."
        return ""

    def _move_claims(self, conn, work_id: int, to_bot: str, handoff_id: int | None = None, *, back: bool = False) -> None:
        """Give a handed-off claim to TO_BOT, with the lead and chat seats its holder had. The holder's other
        claims in that project go too, unless they are being handed off on their own. If TO_BOT can't have it (_refusal),
        nothing changes: this raises, or with BACK (an offer ran out) leaves the claim and its step where they are."""
        new = self.profile_for(to_bot, conn=conn)
        claim = conn.execute("SELECT * FROM active_work WHERE id=?", (work_id,)).fetchone()
        if not claim or claim["bot"] == new:
            return
        refusal = self._refusal(conn, claim, to_bot)
        if refusal:
            if back:
                log.warning("claim #%d stays with %s: %s", work_id, claim["bot"], refusal)
                return
            raise HandoffWorkError(refusal)
        old, ts = claim["bot"], iso(now())
        link = conn.execute("SELECT project, chat FROM talk_work WHERE work=?", (work_id,)).fetchone()
        moving = self._moving(conn, claim, link)
        if link:
            pid, chat = link["project"], link["chat"]
            conn.execute("INSERT OR IGNORE INTO talk_members VALUES(?,?)", (pid, new))
            conn.execute("UPDATE talk_projects SET lead=? WHERE id=? AND lead=?", (new, pid, old))
            conn.execute("""INSERT OR IGNORE INTO talk_people SELECT c.id,? FROM talk_chats c
                JOIN talk_people t ON t.chat=c.id WHERE c.project=? AND t.bot=? AND c.archived IS NULL
                AND (? IS NULL OR c.id=?)""", (new, pid, old, chat, chat))
            conn.execute("UPDATE talk_chats SET lead=? WHERE id=? AND lead=?", (new, chat, old))
        for row in moving:
            paths = json.loads(row["paths"])
            for twin in self._twins(conn, row):
                if twin["bot"] == new:  # the same work: one claim, with the files of both (none means the whole repo)
                    other = json.loads(twin["paths"])
                    paths = sorted({*paths, *other}) if paths and other else []
                    conn.execute("DELETE FROM active_work WHERE id=?", (twin["id"],))
            conn.execute("UPDATE active_work SET bot=?, paths=?, updated_at=? WHERE id=?", (new, json.dumps(paths), ts, row["id"]))
        if link and link["project"] > 1:
            from homebase import jobs
            jobs.step_moved(conn, link["project"], old, new, handoff_id)

    def _tried_lately(self, conn, handoff_id: int, now_dt: datetime) -> set[str]:
        """Bots that let this offer time out, were full or could not be reached within the cooldown."""
        since = now_dt - timedelta(seconds=self.cfg.offer_retry_cooldown_seconds)
        return {r["actor"] for r in conn.execute(
            "SELECT actor, created_at FROM bot_handoff_events WHERE handoff_id=? "
            "AND event IN ('offer_timeout','delivery_failed','delivery_rollover','receiver_full')", (handoff_id,))
            if parse_iso(r["created_at"]) > since}

    def _chain_id_for(self, conn, work_id: int, repo: str, branch: str) -> str:
        prev = conn.execute(
            "SELECT chain_id FROM bot_handoffs WHERE work_id=? AND status IN ('offered','waiting','accepted') "
            "ORDER BY id DESC LIMIT 1",
            (work_id,),
        ).fetchone()
        if prev and prev["chain_id"]:
            return prev["chain_id"]
        return f"chain-{work_id}-{uuid.uuid4().hex[:8]}"

    def _chain_moves(self, conn, chain_id: str) -> int:
        """Count moves in THIS job's chain, excluding reclaimed handoffs."""
        row = conn.execute(
            "SELECT COUNT(*) FROM bot_handoffs WHERE chain_id=? AND status != 'reclaimed'",
            (chain_id,),
        ).fetchone()
        return int(row[0]) if row else 0

    def _commit_base(self, repo: str):
        """What is already on the repo's main or live, or None if this hub cannot see it."""
        if self.work_root is None:
            return None
        from homebase.work import CommitBase
        return CommitBase(self.work_root, repo.strip(), live_commits().get(repo.strip(), ""))

    def publish_handoff(
        self,
        *,
        from_bot: str,
        work_id: int,
        repo: str,
        branch: str,
        goal: str,
        reason: str,
        state_text: str = "",
        next_step: str = "",
        limits_text: str = "",
        provenance: str = "",
        artifact: WorktreeArtifact | None = None,
        patch_text: str = "",
        bundle_b64: str = "",
        withheld_reason: str = "",
        turn_running: bool = False,
        is_drill: bool = False,
        forced_receiver: str = "",
        require_owner: bool = True,
        window_id: str = "",
        deliver_ping: bool = False,
        exclude: set[str] | frozenset[str] = frozenset(),
        given_to: str = "",
        now_dt: datetime | None = None,
    ) -> dict:
        """GIVEN_TO: the owner already chose who gets the work (jobs.py), so nobody has to accept it."""
        if turn_running:
            raise HandoffWorkError("Cannot publish handoff while a turn is still running.")
        for fname, val in (("goal", goal), ("state_text", state_text), ("next_step", next_step),
                           ("limits_text", limits_text), ("provenance", provenance)):
            if val:
                prob = check_text_and_plugins(fname, val)
                if prob:
                    raise HandoffWorkError(f"Refused: {prob}.")

        dt = now_dt or now()
        ts = iso(dt)
        art = artifact or WorktreeArtifact(patch_text=patch_text, bundle_b64=bundle_b64, withheld_reason=withheld_reason)
        p_text = art.patch_text or ""
        b_b64 = art.bundle_b64 or ""
        w_notes = [art.withheld_reason] if art.withheld_reason else []

        # Always scan patch and bundle even when passed directly
        if p_text:
            if len(p_text.encode("utf-8")) > MAX_PATCH_BYTES:
                w_notes.append(f"patch withheld (exceeds {MAX_PATCH_BYTES} bytes)")
                p_text = ""
            else:
                p_prob = check_text_and_plugins("patch", added_lines_only(p_text))
                if p_prob:
                    w_notes.append(f"patch withheld ({p_prob})")
                    p_text = ""
        if b_b64:
            c_log = getattr(art, "commit_log_text", "") or ""
            c_err = check_text_and_plugins("commits", added_lines_only(c_log)) if c_log else ""
            b_err = c_err or scan_bundle_b64(b_b64, self._commit_base(repo))
            if b_err:
                w_notes.append(f"bundle withheld ({b_err})")
                b_b64 = ""

        from_bot = self.canonical_bot(from_bot)
        final_withheld = "; ".join(n for n in w_notes if n)
        pool = self.pool_for(from_bot)
        receiver = forced_receiver if is_drill else given_to or (
            self._receiver_for(from_bot, work_id, exclude, dt) or "")

        with self.db.transaction() as conn:
            thread_id = chain_id = ""
            claim = conn.execute("SELECT bot, thread FROM active_work WHERE id=?", (work_id,)).fetchone()
            if claim:
                thread_id = str(claim["thread"] or "").strip()
            if require_owner and not is_drill:
                if not claim or claim["bot"] not in self.bot_identities(from_bot, conn=conn):
                    raise HandoffWorkError(f"Work claim #{work_id} does not belong to {from_bot}.")
            if not is_drill:
                existing_open = conn.execute(
                    "SELECT id, status, to_bot FROM bot_handoffs WHERE work_id=? AND is_drill=0 AND status IN ('offered','waiting','accepted') LIMIT 1",
                    (work_id,),
                ).fetchone()
                if existing_open and existing_open["status"] == "accepted" and existing_open["to_bot"] == from_bot:
                    # The bot that took it over is now at its own limit: that handoff ends, the chain goes on.
                    chain_id = self._chain_id_for(conn, work_id, repo, branch)
                    conn.execute("UPDATE bot_handoffs SET status='done', updated_at=? WHERE id=?",
                                 (ts, existing_open["id"]))
                    conn.execute(
                        "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                        (existing_open["id"], from_bot, "handed_on", "", ts))
                elif existing_open:
                    raise HandoffWorkError(
                        f"Work claim #{work_id} already has open handoff #{existing_open['id']} ({existing_open['status']})."
                    )

            chain_id = chain_id or self._chain_id_for(conn, work_id, repo, branch)
            prior_moves = self._chain_moves(conn, chain_id)
            move_count = prior_moves + 1

            if given_to:
                status = "accepted"
            elif move_count > self.cfg.max_moves:
                status = "escalated"
                receiver = ""
            elif receiver:
                status = "offered"
            else:
                status = "waiting"

            cur = conn.execute(
                """INSERT INTO bot_handoffs(
                    chain_id, work_id, from_bot, to_bot, pool, reason, status, repo, branch,
                    base_commit, head_commit, goal, state_text, next_step, limits_text, provenance,
                    patch_text, bundle_b64, withheld_reason, move_count, is_drill,
                    owner_notified, wake_held, window_id, thread_id, offer_idle_since, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?)""",
                (
                    chain_id, work_id, from_bot, receiver, pool, reason, status, repo.strip(), branch.strip(),
                    art.base_commit, art.head_commit, goal.strip()[:400], state_text.strip()[:4000],
                    next_step.strip()[:2000], limits_text.strip()[:2000], provenance.strip()[:400],
                    p_text, b_b64, final_withheld, move_count, 1 if is_drill else 0, 0 if given_to else 1, window_id, thread_id,
                    (ts if (status == "offered" and receiver and self._receiver_is_idle(conn, receiver)) else ""),
                    ts, ts,
                ),
            )
            hid = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                (hid, from_bot, status, f"reason={reason}; to={receiver or 'none'}; move={move_count}", ts),
            )
            conn.execute(
                "UPDATE bot_handoff_drafts SET active=0, worked_in_window=0, updated_at=? WHERE bot_handle=? AND work_id=?",
                (ts, from_bot, work_id),
            )
            row = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
            summary = _summary_row(row)
            if not is_drill:
                from homebase import jobs
                jobs.link_handoff(conn, work_id, hid, waiting=status != "offered")
            if status == "offered" and not is_drill:
                self._move_claims(conn, work_id, receiver, hid)
            if deliver_ping and status == "offered" and receiver:
                self._deliver_mailbox_ping_in_conn(conn, summary)
                row = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
                summary = _summary_row(row)

        summary["notify_owner_now"] = status in ("waiting", "escalated")
        return summary

    def _deliver_mailbox_ping_in_conn(self, conn, handoff: dict, *, artifact_dir: str = "") -> int | None:
        """Drop a compact handoff ping into the receiver's pull mailbox inside an open transaction."""
        to_bot = handoff.get("to_bot") or ""
        if not to_bot:
            return None
        from homebase import channels

        hid = int(handoff["id"])
        req_id = f"handoff-drill-{hid}-to-{to_bot}" if handoff.get("is_drill") else f"handoff-{hid}-to-{to_bot}"

        resolved_dir = (artifact_dir or handoff.get("artifact_dir") or "").strip().rstrip("/")
        if not resolved_dir:
            prow = conn.execute(
                "SELECT artifact_dir FROM bot_runner_state WHERE bot_handle=? AND artifact_dir!='' LIMIT 1",
                (self.canonical_bot(to_bot, conn=conn),),
            ).fetchone()
            if prow:
                resolved_dir = (prow["artifact_dir"] or "").strip().rstrip("/")

        lines = [
            f"[AUTO-HANDOFF #{hid}] @{handoff['from_bot']} handed off {handoff['repo']} ({handoff['branch']}).",
            f"Goal: {handoff['goal']}",
            f"Reason: {handoff['reason']}",
        ]
        if handoff.get("has_patch"):
            p_path = f"{resolved_dir}/handoff-{hid}.patch" if resolved_dir else f"handoffs/handoff-{hid}.patch"
            lines.append(f"Patch file: {p_path} (apply with: git apply {p_path})")
        if handoff.get("has_bundle"):
            b_path = f"{resolved_dir}/handoff-{hid}.bundle" if resolved_dir else f"handoffs/handoff-{hid}.bundle"
            lines.append(f"Bundle file: {b_path} (fetch with: git fetch {b_path})")
        if handoff.get("withheld_reason"):
            lines.append(f"Artifact note: {handoff['withheld_reason']}")
        lines.append(
            f"Call get_work_handoff(id={hid}) and respond_work_handoff(id={hid}, action='accept') to take it. "
            f"{PERMISSION_NOTICE}"
        )
        msg_text = "\n".join(lines)[:1200]

        channels.install(conn)
        target_prof = self._ensure_adopted_profile(conn, to_bot, role="receiver")
        sender_prof = self._ensure_adopted_profile(conn, handoff["from_bot"], role="sender")
        try:
            res_msg = channels.enqueue(conn, target_prof, sender_prof, {"text": msg_text, "request_id": req_id}, handoff=True)
        except ValueError as exc:
            raise HandoffWorkError(str(exc)) from exc
        mid = None
        if "#" in res_msg:
            try:
                mid = int(res_msg.split("#", 1)[1].rstrip("."))
            except ValueError:
                mid = None
        conn.execute(
            "UPDATE bot_handoffs SET mailbox_msg_id=COALESCE(?, mailbox_msg_id), artifact_dir=? WHERE id=?",
            (mid, resolved_dir, hid),
        )
        return mid

    def deliver_mailbox_ping(self, handoff: dict, *, artifact_dir: str = "", conn=None) -> int | None:
        """Drop a compact handoff ping into the receiver's pull mailbox (channel_messages)."""
        to_bot = handoff.get("to_bot") or ""
        if not to_bot:
            return None
        if conn is not None:
            return self._deliver_mailbox_ping_in_conn(conn, handoff, artifact_dir=artifact_dir)
        with self.db.transaction() as c:
            return self._deliver_mailbox_ping_in_conn(c, handoff, artifact_dir=artifact_dir)

    def notify_owner_if_needed(self, handoff: dict, *, board=None, owner_handle: str = "jak") -> bool:
        """Notify owner ONCE on the ops board channel when nobody has room or bounce cap is hit."""
        hid = int(handoff["id"])
        if handoff.get("status") not in ("waiting", "escalated") or handoff.get("is_drill"):
            return False
        with self.db.transaction() as conn:
            row = conn.execute("SELECT owner_notified, status FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
            if not row or row["owner_notified"]:
                return False
            conn.execute("UPDATE bot_handoffs SET owner_notified=1 WHERE id=?", (hid,))
        if board is not None:
            owner = (owner_handle or "jak").lstrip("@")
            body = (
                f"@{owner} Automatic handoff #{hid} ({handoff['repo']} {handoff['branch']}) from "
                f"{handoff['from_bot']} is {handoff['status']} (reason: {handoff['reason']}).\n\n"
                f"Goal: {handoff['goal']}\n"
                f"No other unheld bot currently has enough headroom (or max moves reached). "
                f"Check /handoffs to unhold a bot or wait for the next usage reset."
            )
            try:
                board.post(
                    author="hub-handoffs",
                    channel="ops",
                    title=f"Handoff #{hid} {handoff['status']}: {handoff['repo']} ({handoff['branch']})",
                    body=body,
                    tags=["handoff", handoff["status"]],
                    via="cli",
                    _system=True,
                )
            except Exception:
                pass
        return True

    def not_changing_hands(self, drafts: list[dict]) -> list[dict]:
        """The drafts without those whose work the owner already gave to another bot."""
        from homebase import jobs
        with self.db.connect() as conn:
            return [d for d in drafts if not jobs.changing_hands(conn, d["work_id"])]

    def trigger_pool_handoffs(
        self,
        bot_handle: str,
        *,
        window_id: str,
        reason: str,
        turn_running: bool = False,
        capture_fn=None,
        board=None,
        owner_handle: str = "jak",
        now_dt: datetime | None = None,
    ) -> list[dict]:
        """Publish handoffs for all live drafts of bot_handle.

        Does NOT mark the window as fired when there are no live drafts (so work started
        later in the same window can still move). Marks per (pool, window_id, bot_handle)
        when at least one draft is processed.
        """
        if not self.is_enabled():
            return []
        if turn_running:
            raise HandoffWorkError("Cannot trigger handoffs while a turn is running.")
        bot_handle = self.canonical_bot(bot_handle)
        pool = self.pool_for(bot_handle)
        drafts = self.not_changing_hands(self.list_live_drafts(bot_handle))
        if not drafts:
            return []
        results: list[dict] = []
        try:
            for d in drafts:
                try:
                    art = capture_fn(d["worktree"]) if (capture_fn and d.get("worktree")) else None
                    failed_receivers: set[str] = set()
                    h = None
                    for _attempt in range(max(len(self.cfg.receiver_order), 1) + 1):
                        cand = self._receiver_for(bot_handle, int(d["work_id"]), failed_receivers, now_dt)
                        if not cand and failed_receivers:
                            break  # nobody could be reached: offer it anyway, try_auto_assign sends it again
                        try:
                            h = self.publish_handoff(
                                from_bot=bot_handle,
                                work_id=int(d["work_id"]),
                                repo=d["repo"],
                                branch=d["branch"],
                                goal=d["goal"] or f"Continue {d['repo']} {d['branch']}",
                                reason=reason,
                                state_text=d["state_text"],
                                next_step=d["next_step"],
                                limits_text=d["limits_text"],
                                provenance=d["provenance"],
                                artifact=art,
                                turn_running=False,
                                window_id=window_id,
                                forced_receiver=cand or "",
                                deliver_ping=bool(cand),
                                exclude=failed_receivers,
                                now_dt=now_dt,
                            )
                            break
                        except Exception as exc:
                            log.warning(
                                "handoff tick error in trigger_pool_handoffs.deliver for %s->%s: %s",
                                bot_handle, cand or "none", type(exc).__name__,
                            )
                            if not cand:
                                raise
                            failed_receivers.add(cand)
                    if h is None:
                        h = self.publish_handoff(
                            from_bot=bot_handle,
                            work_id=int(d["work_id"]),
                            repo=d["repo"],
                            branch=d["branch"],
                            goal=d["goal"] or f"Continue {d['repo']} {d['branch']}",
                            reason=reason,
                            state_text=d["state_text"],
                            next_step=d["next_step"],
                            limits_text=d["limits_text"],
                            provenance=d["provenance"],
                            artifact=art,
                            turn_running=False,
                            window_id=window_id,
                            deliver_ping=False,
                            now_dt=now_dt,
                        )
                    if h.get("notify_owner_now"):
                        self.notify_owner_if_needed(h, board=board, owner_handle=owner_handle)
                    results.append(h)
                except Exception as exc:
                    log.warning(
                        "handoff tick error in trigger_pool_handoffs for %s: %s",
                        bot_handle, type(exc).__name__,
                    )
                    results.append({"work_id": d["work_id"], "refused": str(exc)})
        finally:
            if any("id" in r and not r.get("refused") for r in results):
                self.mark_window_fired(pool, window_id, bot_handle, now_dt=now_dt)
        return results

    def accept_handoff(
        self,
        handoff_id: int,
        bot_handle: str,
        *,
        worktree: str = "",
        now_dt: datetime | None = None,
    ) -> dict:
        """Atomically accept a handoff and move active_work to bot_handle in one transaction."""
        bot_handle = self.canonical_bot(bot_handle)
        dt = now_dt or now()
        ts = iso(dt)
        with self.db.connect() as conn:
            pre = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
        if not pre:
            raise HandoffWorkError(f"Handoff #{handoff_id} not found.")
        is_drill = bool(pre["is_drill"])
        if not is_drill:
            if self.is_held(bot_handle):
                raise HandoffWorkError(f"Bot {bot_handle} is on hold and cannot accept handoffs.")
            if bot_handle in self._job_excludes(pre["work_id"]):
                raise HandoffWorkError("Another bot has to do this check: you did the work it checks.")
            pool = self.pool_for(bot_handle)
            if self.no_account(pool):
                raise HandoffWorkError(f"Bot {bot_handle} does not have a mapped usage pool.")
            with self.db.connect() as conn:
                prow = conn.execute("SELECT * FROM bot_usage_pools WHERE pool=?", (pool,)).fetchone()
            if prow and prow["status"] == "ok" and not self._pool_stale(prow["updated_at"], dt):
                if self._frozen_after_reset(prow):
                    if not self._frozen_receiver_ok(prow, dt):
                        raise HandoffWorkError(f"Bot {bot_handle} does not have enough usage headroom to accept.")
                else:
                    p5, p7 = prow["pct_5h"], prow["pct_weekly"]
                    if (p5 is not None and p5 >= self.cfg.headroom_5h_pct) or (
                        p7 is not None and p7 >= self.cfg.headroom_weekly_pct
                    ):
                        raise HandoffWorkError(f"Bot {bot_handle} does not have enough usage headroom to accept.")

        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if not row:
                raise HandoffWorkError(f"Handoff #{handoff_id} not found.")
            if row["status"] not in ("offered", "waiting"):
                raise HandoffWorkError(f"Handoff #{handoff_id} is {row['status']} and cannot be accepted.")
            if row["status"] == "offered" and row["to_bot"] and row["to_bot"] != bot_handle:
                raise HandoffWorkError(f"Handoff #{handoff_id} was offered to {row['to_bot']}, not {bot_handle}.")
            if row["from_bot"] == bot_handle:
                raise HandoffWorkError("Sender cannot accept its own handoff; wait for reset to reclaim.")

            conn.execute(
                "UPDATE bot_handoffs SET status='accepted', to_bot=?, wake_held=1, updated_at=? WHERE id=?",
                (bot_handle, ts, handoff_id),
            )
            work_bot = self.profile_for(bot_handle, conn=conn)
            existing = conn.execute("SELECT * FROM active_work WHERE id=?", (row["work_id"],)).fetchone()
            if existing:
                self._move_claims(conn, existing["id"], bot_handle, handoff_id)
                conn.execute(
                    "UPDATE active_work SET bot=?, worktree=?, updated_at=? WHERE id=?",
                    (work_bot, worktree or existing["worktree"], ts, existing["id"]),
                )
            else:
                conn.execute(
                    """INSERT INTO active_work(bot, repo, branch, goal, paths, worktree, base, thread, updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(bot, repo, branch) DO UPDATE SET updated_at=excluded.updated_at""",
                    (work_bot, row["repo"], row["branch"], row["goal"], "[]", worktree, row["base_commit"], "", ts),
                )
            conn.execute(
                "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                (handoff_id, bot_handle, "accepted", f"worktree={worktree}", ts),
            )
            updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
        return _summary_row(updated)

    def complete_handoff(self, handoff_id: int, bot_handle: str, *, note: str = "") -> dict:
        bot_handle = self.canonical_bot(bot_handle)
        ts = iso(now())
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if not row:
                raise HandoffWorkError(f"Handoff #{handoff_id} not found.")
            if row["status"] != "accepted":
                raise HandoffWorkError(f"Handoff #{handoff_id} is {row['status']}; only accepted handoffs can be completed.")
            if row["to_bot"] != bot_handle:
                raise HandoffWorkError(f"Only assigned bot {row['to_bot']} can complete handoff #{handoff_id}.")
            conn.execute(
                "UPDATE bot_handoffs SET status='done', updated_at=? WHERE id=?", (ts, handoff_id)
            )
            conn.execute(
                "UPDATE bot_handoff_drafts SET active=0, worked_in_window=0 WHERE work_id=?",
                (row["work_id"],),
            )
            if row["is_drill"]:
                conn.execute("DELETE FROM active_work WHERE id=?", (row["work_id"],))
                conn.execute(
                    "UPDATE bot_handoff_drills SET status='done', updated_at=? WHERE handoff_id=?",
                    (ts, handoff_id),
                )
            conn.execute(
                "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                (handoff_id, bot_handle, "done", (note or "")[:500], ts),
            )
            updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
        return _summary_row(updated)

    def escalate_handoff(self, handoff_id: int, actor: str, *, reason: str = "", board=None, owner_handle: str = "jak") -> dict:
        ts = iso(now())
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if not row:
                raise HandoffWorkError(f"Handoff #{handoff_id} not found.")
            if row["status"] not in ("offered", "waiting", "accepted"):
                raise HandoffWorkError(f"Handoff #{handoff_id} is {row['status']} and cannot be escalated.")
            if actor not in (row["from_bot"], row["to_bot"], "owner", "runner"):
                raise HandoffWorkError(f"{actor} is not allowed to escalate handoff #{handoff_id}.")
            conn.execute(
                "UPDATE bot_handoffs SET status='escalated', updated_at=? WHERE id=?", (ts, handoff_id)
            )
            conn.execute(
                "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                (handoff_id, actor, "escalated", (reason or "")[:500], ts),
            )
            updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
        summary = _summary_row(updated)
        summary["notify_owner_now"] = True
        self.notify_owner_if_needed(summary, board=board, owner_handle=owner_handle)
        return summary

    def reclaim_handoff(self, handoff_id: int, bot_handle: str, *, now_dt: datetime | None = None, allow_stale_after_reset: bool = False) -> dict:
        """Reclaim a waiting/offered handoff when server-side pool readings confirm headroom is back.

        Reactivates the sender's draft and sends ONE mailbox ping telling the sender to continue.
        """
        bot_handle = self.canonical_bot(bot_handle)
        dt = now_dt or now()
        ts = iso(dt)
        if not allow_stale_after_reset and not self.has_headroom(bot_handle, now_dt=dt):
            raise HandoffWorkError(f"Cannot reclaim: {bot_handle}'s usage window has not reset with headroom yet.")
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if not row:
                raise HandoffWorkError(f"Handoff #{handoff_id} not found.")
            if row["from_bot"] != bot_handle:
                raise HandoffWorkError(f"Only original owner {row['from_bot']} can reclaim handoff #{handoff_id}.")
            if row["status"] not in ("waiting", "offered"):
                raise HandoffWorkError(f"Handoff #{handoff_id} is {row['status']} and cannot be reclaimed.")
            claim = conn.execute("SELECT * FROM active_work WHERE id=?", (row["work_id"],)).fetchone()
            refusal = self._refusal(conn, claim, bot_handle) if claim else ""
            if refusal:
                raise HandoffWorkError(f"Cannot reclaim yet: {refusal}")
            conn.execute(
                "UPDATE bot_handoffs SET status='reclaimed', wake_held=0, updated_at=? WHERE id=?",
                (ts, handoff_id),
            )
            self._move_claims(conn, row["work_id"], bot_handle)
            # Reactivate sender's draft so if it hits limit again in the new window it can still hand off
            cur_d = conn.execute(
                "UPDATE bot_handoff_drafts SET active=1, worked_in_window=1, updated_at=? "
                "WHERE bot_handle=? AND work_id=?",
                (ts, bot_handle, row["work_id"]),
            )
            if cur_d.rowcount == 0:
                claim = conn.execute("SELECT worktree FROM active_work WHERE id=?", (row["work_id"],)).fetchone()
                wt = claim["worktree"] if claim else ""
                conn.execute(
                    """INSERT OR REPLACE INTO bot_handoff_drafts(
                        bot_handle, work_id, repo, branch, goal, state_text, next_step,
                        limits_text, provenance, worktree, worked_in_window, active, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,1,1,?)""",
                    (
                        bot_handle, row["work_id"], row["repo"], row["branch"], row["goal"],
                        row["state_text"], row["next_step"], row["limits_text"], row["provenance"], wt, ts,
                    ),
                )
            conn.execute(
                "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                (handoff_id, bot_handle, "reclaimed", "server verified usage reset; draft reactivated", ts),
            )
            updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
            # Send ONE mailbox ping telling sender to continue (Item 4)
            from homebase import channels
            channels.install(conn)
            try:
                sender_prof = self._ensure_adopted_profile(conn, bot_handle, role="sender")
                msg = (
                    f"[AUTO-HANDOFF #{handoff_id} RECLAIMED] Your usage window reset while nobody else had room "
                    f"for {row['repo']} ({row['branch']}). Your draft is active again — please continue work #{row['work_id']}."
                )
                channels.enqueue(
                    conn,
                    sender_prof,
                    sender_prof,
                    {"text": msg, "request_id": f"handoff-{handoff_id}-reclaim-{bot_handle}"},
                )
            except Exception as exc:
                log.warning(
                    "handoff tick error in reclaim_handoff.ping for %s: %s",
                    bot_handle, type(exc).__name__,
                )
        return _summary_row(updated)

    def _receiver_is_idle(self, conn, bot_handle: str) -> bool:
        row = conn.execute(
            "SELECT is_idle FROM bot_runner_state WHERE bot_handle = ?",
            (self.canonical_bot(bot_handle, conn=conn),),
        ).fetchone()
        return True if row is None else bool(row["is_idle"])

    def move_offers_from_full_receiver(self, bot_handle: str, *, now_dt: datetime | None = None) -> list[dict]:
        """If an offered receiver turns out to be full (cutoff or a real over-limit reading), move the offer on."""
        dt = now_dt or now()
        ts = iso(dt)
        bot_handle = self.canonical_bot(bot_handle)
        moved: list[dict] = []
        with self.db.connect() as conn:
            offers = conn.execute(
                "SELECT * FROM bot_handoffs WHERE status='offered' AND is_drill=0 AND to_bot=?",
                (bot_handle,),
            ).fetchall()
            prev_timeouts_by_hid = {}
            for row in offers:
                prev_timeouts_by_hid[int(row["id"])] = {
                    r["actor"]
                    for r in conn.execute(
                        "SELECT actor FROM bot_handoff_events WHERE handoff_id=? AND event IN ('offer_timeout','receiver_full')",
                        (int(row["id"]),),
                    )
                }
        for row in offers:
            hid = int(row["id"])
            exclude = set(prev_timeouts_by_hid.get(hid, set()))
            exclude.add(bot_handle)
            next_bot = self._receiver_for(row["from_bot"], row["work_id"], exclude, dt)
            with self.db.transaction() as conn:
                if next_bot:
                    conn.execute(
                        "UPDATE bot_handoffs SET status='offered', to_bot=?, offer_idle_since='', updated_at=? WHERE id=? AND status='offered'",
                        (next_bot, ts, hid),
                    )
                    conn.execute(
                        "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                        (hid, bot_handle, "receiver_full", f"@{bot_handle} turned out to be full; reassigned to {next_bot}", ts),
                    )
                    self._move_claims(conn, row["work_id"], next_bot, hid)
                else:
                    conn.execute(
                        "UPDATE bot_handoffs SET status='waiting', to_bot='', offer_idle_since='', updated_at=? WHERE id=? AND status='offered'",
                        (ts, hid),
                    )
                    conn.execute(
                        "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                        (hid, bot_handle, "receiver_full", f"@{bot_handle} turned out to be full; no other bot has room", ts),
                    )
                    self._move_claims(conn, row["work_id"], row["from_bot"], hid, back=True)
                updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
            summary = _summary_row(updated)
            if summary["status"] == "offered":
                try:
                    self.deliver_mailbox_ping(summary)
                except HandoffWorkError:
                    pass
            moved.append(summary)
        return moved

    def try_auto_assign(self, *, board=None, owner_handle: str = "jak", now_dt: datetime | None = None) -> list[dict]:
        """Re-check timed-out offers and waiting handoffs.

        - Offered handoffs unanswered for >= cfg.offer_timeout_seconds roll over to the next
          eligible receiver (or move to waiting + notify owner if nobody else has room).
        - Waiting handoffs assign to any newly-free receiver, or reclaim for sender if reset.
        """
        if not self.is_enabled():
            return []
        dt = now_dt or now()
        ts = iso(dt)
        assigned: list[dict] = []

        # 0. Retry undelivered real offers (mailbox_msg_id IS NULL); roll over after 3 delivery failures
        with self.db.connect() as conn:
            undelivered = conn.execute(
                "SELECT * FROM bot_handoffs WHERE status='offered' AND is_drill=0 AND mailbox_msg_id IS NULL ORDER BY id"
            ).fetchall()
        for row in undelivered:
            hid = int(row["id"])
            to_bot = row["to_bot"] or ""
            from_bot = row["from_bot"]
            if not to_bot:
                continue
            try:
                self.deliver_mailbox_ping(_summary_row(row))
                continue
            except Exception as exc:
                log.warning(
                    "handoff tick error in try_auto_assign.retry_ping for %s: %s",
                    to_bot, type(exc).__name__,
                )
                with self.db.transaction() as conn:
                    conn.execute(
                        "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                        (hid, to_bot, "delivery_failed", type(exc).__name__, ts),
                    )
                    fail_cnt = conn.execute(
                        "SELECT count(*) FROM bot_handoff_events WHERE handoff_id=? AND actor=? AND event='delivery_failed'",
                        (hid, to_bot),
                    ).fetchone()[0]
                    prev_bad = {
                        r["actor"]
                        for r in conn.execute(
                            "SELECT actor FROM bot_handoff_events WHERE handoff_id=? AND event IN ('offer_timeout','delivery_failed')",
                            (hid,),
                        )
                    }
                if fail_cnt >= 3:
                    exclude = set(prev_bad) | {to_bot}
                    next_bot = self._receiver_for(from_bot, row["work_id"], exclude, dt)
                    moved_s = None
                    if next_bot:
                        try:
                            with self.db.transaction() as conn:
                                cur = conn.execute(
                                    "UPDATE bot_handoffs SET status='offered', to_bot=?, mailbox_msg_id=NULL, offer_idle_since='', updated_at=? "
                                    "WHERE id=? AND status='offered'",
                                    (next_bot, ts, hid),
                                )
                                if cur.rowcount:
                                    conn.execute(
                                        "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                                        (hid, to_bot, "delivery_rollover", f"delivery failed {fail_cnt}x; reassigned to {next_bot}", ts),
                                    )
                                    self._move_claims(conn, row["work_id"], next_bot, hid)
                                    updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
                                    moved_s = _summary_row(updated)
                                    self._deliver_mailbox_ping_in_conn(conn, moved_s)
                                    updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
                                    moved_s = _summary_row(updated)
                        except Exception as exc2:
                            log.warning(
                                "handoff tick error in try_auto_assign.rollover_ping for %s: %s",
                                next_bot, type(exc2).__name__,
                            )
                            moved_s = None
                    if moved_s is None:
                        with self.db.transaction() as conn:
                            cur = conn.execute(
                                "UPDATE bot_handoffs SET status='waiting', to_bot='', mailbox_msg_id=NULL, offer_idle_since='', updated_at=? "
                                "WHERE id=? AND status='offered'",
                                (ts, hid),
                            )
                            if cur.rowcount:
                                conn.execute(
                                    "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                                    (hid, to_bot, "delivery_rollover", f"delivery failed {fail_cnt}x; moved to waiting", ts),
                                )
                                self._move_claims(conn, row["work_id"], from_bot, hid, back=True)
                                updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
                                moved_s = _summary_row(updated)
                                moved_s["notify_owner_now"] = True
                    if moved_s is not None:
                        assigned.append(moved_s)
                        if moved_s.get("notify_owner_now"):
                            self.notify_owner_if_needed(moved_s, board=board, owner_handle=owner_handle)

        # 1. Roll over unanswered offers past offer_timeout_seconds (ONLY counted while receiver is idle — Item 10)
        with self.db.connect() as conn:
            offered = conn.execute("SELECT * FROM bot_handoffs WHERE status='offered' ORDER BY id").fetchall()
            idle_by_bot = {r["bot_handle"]: bool(r["is_idle"]) for r in conn.execute("SELECT bot_handle, is_idle FROM bot_runner_state")}
        for row in offered:
            hid = int(row["id"])
            to_bot = row["to_bot"] or ""
            receiver_idle = idle_by_bot.get(to_bot, True)
            if not receiver_idle:
                # Receiver is actively mid-turn -> pause/clear idle timer so active work never times out!
                if row["offer_idle_since"]:
                    with self.db.transaction() as conn:
                        conn.execute("UPDATE bot_handoffs SET offer_idle_since='' WHERE id=? AND status='offered'", (hid,))
                continue
            idle_since = row["offer_idle_since"] or ""
            if not idle_since:
                # Start the idle timer now (if offer was just created while idle and never stamped, fall back to updated_at
                # only when updated_at is already stamped and receiver has no busy record; otherwise stamp now)
                with self.db.connect() as conn:
                    has_pool = conn.execute("SELECT 1 FROM bot_runner_state WHERE bot_handle=?", (self.canonical_bot(to_bot, conn=conn),)).fetchone() is not None
                idle_since = row["updated_at"] if not has_pool else ts
                with self.db.transaction() as conn:
                    conn.execute("UPDATE bot_handoffs SET offer_idle_since=? WHERE id=? AND status='offered'", (idle_since, hid))
            try:
                age = (dt - parse_iso(idle_since)).total_seconds()
            except Exception:
                continue
            if age < self.cfg.offer_timeout_seconds:
                continue
            prev_to = row["to_bot"] or ""
            from_bot = row["from_bot"]
            if row["is_drill"]:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE bot_handoffs SET status='cancelled', offer_idle_since='', updated_at=? WHERE id=? AND status='offered'",
                        (ts, hid),
                    )
                    conn.execute(
                        "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                        (hid, prev_to or from_bot, "drill_timeout", f"drill timed out after {int(age)}s waiting for @{prev_to}", ts),
                    )
                    conn.execute(
                        "UPDATE bot_handoff_drills SET status='failed', error=?, updated_at=? WHERE handoff_id=?",
                        (f"Timed out after {int(age)}s waiting for @{prev_to} to accept", ts, hid),
                    )
                    conn.execute(
                        "DELETE FROM active_work WHERE repo='drill-handoff-check' AND branch=?",
                        (row["branch"],),
                    )
                continue
            with self.db.connect() as conn:
                prev_timeouts = {
                    r["actor"]
                    for r in conn.execute(
                        "SELECT actor FROM bot_handoff_events WHERE handoff_id=? AND event='offer_timeout'",
                        (hid,),
                    )
                }
            exclude = set(prev_timeouts)
            if prev_to:
                exclude.add(prev_to)
            next_bot = self._receiver_for(from_bot, row["work_id"], exclude, dt)
            rolled_s = None
            if next_bot:
                try:
                    with self.db.transaction() as conn:
                        cur = conn.execute(
                            "UPDATE bot_handoffs SET status='offered', to_bot=?, mailbox_msg_id=NULL, offer_idle_since='', updated_at=? WHERE id=? AND status='offered'",
                            (next_bot, ts, hid),
                        )
                        if cur.rowcount:
                            conn.execute(
                                "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                                (hid, prev_to or "runner", "offer_timeout", f"no answer after {int(age)}s; reassigned to {next_bot}", ts),
                            )
                            self._move_claims(conn, row["work_id"], next_bot, hid)
                            updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
                            s = _summary_row(updated)
                            self._deliver_mailbox_ping_in_conn(conn, s)
                            updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
                            rolled_s = _summary_row(updated)
                except Exception as exc:
                    log.warning(
                        "handoff tick error in try_auto_assign.timeout_ping for %s: %s",
                        next_bot, type(exc).__name__,
                    )
                    rolled_s = None
            if rolled_s is None and not next_bot:
                with self.db.transaction() as conn:
                    cur = conn.execute(
                        "UPDATE bot_handoffs SET status='waiting', to_bot='', mailbox_msg_id=NULL, offer_idle_since='', updated_at=? WHERE id=? AND status='offered'",
                        (ts, hid),
                    )
                    if cur.rowcount:
                        conn.execute(
                            "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                            (hid, prev_to or "runner", "offer_timeout", f"no answer after {int(age)}s; no other bot has room", ts),
                        )
                        self._move_claims(conn, row["work_id"], from_bot, hid, back=True)
                        updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
                        rolled_s = _summary_row(updated)
                        rolled_s["notify_owner_now"] = True
            if rolled_s is not None:
                assigned.append(rolled_s)
                if rolled_s.get("notify_owner_now"):
                    self.notify_owner_if_needed(rolled_s, board=board, owner_handle=owner_handle)

        # 2. Assign waiting handoffs to newly-free receivers or reclaim for reset sender
        with self.db.connect() as conn:
            waiting = conn.execute("SELECT * FROM bot_handoffs WHERE status='waiting' ORDER BY id").fetchall()

        for row in waiting:
            hid = int(row["id"])
            from_bot = row["from_bot"]
            with self.db.connect() as conn:
                tried = self._tried_lately(conn, hid, dt)
            receiver = self._receiver_for(from_bot, row["work_id"], tried, dt)
            if receiver:
                try:
                    with self.db.transaction() as conn:
                        cur = conn.execute(
                            "UPDATE bot_handoffs SET status='offered', to_bot=?, mailbox_msg_id=NULL, offer_idle_since='', updated_at=? WHERE id=? AND status='waiting'",
                            (receiver, ts, hid),
                        )
                        if cur.rowcount:
                            conn.execute(
                                "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                                (hid, "runner", "offered", f"auto-assigned to {receiver}", ts),
                            )
                            self._move_claims(conn, row["work_id"], receiver, hid)
                            updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
                            s = _summary_row(updated)
                            self._deliver_mailbox_ping_in_conn(conn, s)
                            updated = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (hid,)).fetchone()
                            assigned.append(_summary_row(updated))
                except Exception as exc:
                    log.warning(
                        "handoff tick error in try_auto_assign.waiting_ping for %s: %s",
                        receiver, type(exc).__name__,
                    )
            elif not self.is_held(from_bot) and self.has_headroom(from_bot, now_dt=dt):
                try:
                    assigned.append(self.reclaim_handoff(hid, from_bot, now_dt=dt))
                except HandoffWorkError as exc:  # it stays waiting and is tried again; the sender's own work may go on
                    log.info("handoff #%d stays waiting: %s", hid, exc)
                    with self.db.transaction() as conn:
                        conn.execute("UPDATE bot_handoffs SET wake_held=0 WHERE id=? AND status='waiting'", (hid,))
        return assigned

    # ---- Read views & runner-only artifact download ----

    def list_handoffs(self, *, status: str = "", limit: int = 50) -> list[dict]:
        """Lean metadata listing: selects flags and byte sizes ONLY (never loads patch/bundle blobs)."""
        cols = (
            "id, chain_id, work_id, from_bot, to_bot, pool, reason, status, repo, branch, "
            "base_commit, head_commit, goal, state_text, next_step, limits_text, provenance, "
            "withheld_reason, move_count, is_drill, owner_notified, wake_held, window_id, thread_id, "
            "offer_idle_since, artifact_dir, mailbox_msg_id, created_at, updated_at, "
            "(CASE WHEN patch_text != '' THEN 1 ELSE 0 END) AS has_patch, "
            "LENGTH(CAST(patch_text AS BLOB)) AS patch_bytes, "
            "(CASE WHEN bundle_b64 != '' THEN 1 ELSE 0 END) AS has_bundle, "
            "((LENGTH(bundle_b64) * 3) / 4) AS bundle_bytes"
        )
        with self.db.connect() as conn:
            if status:
                rows = conn.execute(
                    f"SELECT {cols} FROM bot_handoffs WHERE status=? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT {cols} FROM bot_handoffs ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["has_patch"] = bool(d["has_patch"])
            d["has_bundle"] = bool(d["has_bundle"])
            d["patch_bytes"] = int(d["patch_bytes"] or 0)
            d["bundle_bytes"] = int(d["bundle_bytes"] or 0)
            out.append(d)
        return out

    def get_handoff(self, handoff_id: int) -> dict | None:
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
            if not row:
                return None
            events = [
                dict(e)
                for e in conn.execute(
                    "SELECT * FROM bot_handoff_events WHERE handoff_id=? ORDER BY id", (handoff_id,)
                ).fetchall()
            ]
        out = _summary_row(row)
        out["events"] = events
        out["permission_notice"] = PERMISSION_NOTICE
        return out

    def get_artifact(self, handoff_id: int, caller_bot: str) -> dict | None:
        """Runner-only download of raw patch/bundle bytes so runner writes files into receiver workspace."""
        caller_bot = self.canonical_bot(caller_bot)
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM bot_handoffs WHERE id=?", (handoff_id,)).fetchone()
        if not row:
            return None
        if caller_bot not in (row["to_bot"], row["from_bot"], "owner") and row["status"] != "waiting":
            return None
        return {
            "id": int(row["id"]),
            "patch_text": row["patch_text"] or "",
            "bundle_b64": row["bundle_b64"] or "",
            "withheld_reason": row["withheld_reason"] or "",
        }

    # ---- Isolated Drill (never writes to bot_usage_pools, never touches bot_holds) ----

    def pick_drill_bots(self, *, now_dt: datetime | None = None) -> tuple[str, str]:
        """Pick two running, unheld bots on different pools for the drill, or explain which are missing."""
        dt = now_dt or now()
        holds = self.list_holds()
        order = list(self.cfg.receiver_order)
        for b in self.cfg.bot_pools:
            if b not in order:
                order.append(b)
        with self.db.connect() as conn:
            runner_rows = {r["bot_handle"]: r["updated_at"] for r in conn.execute("SELECT bot_handle, updated_at FROM bot_runner_state")}
        missing: list[str] = []
        live: list[str] = []
        for b in order:
            b = self.canonical_bot(b)
            if (holds.get(b) or {}).get("held") or self.is_held(b):
                continue
            if self._runner_live(b, runner_rows, dt):
                if b not in live:
                    live.append(b)
            else:
                missing.append(b)
        for i, a in enumerate(live):
            for b in live[i + 1:]:
                if self.pool_for(a) != self.pool_for(b) and not self.no_account(self.pool_for(a)) and not self.no_account(self.pool_for(b)):
                    return a, b
        if len(live) < 2:
            names = ", ".join(missing) if missing else "none configured"
            raise HandoffWorkError(
                f"Drill needs two running, unheld bots on different pools. Not running: {names}."
            )
        raise HandoffWorkError(
            "Drill needs two running, unheld bots on different pools. Running bots share one pool: "
            + ", ".join(live) + "."
        )

    def queue_drill(self, *, from_bot: str, to_bot: str) -> dict:
        if not from_bot or not to_bot or from_bot == to_bot:
            raise HandoffWorkError("Pick two different bots for the drill.")
        ts = iso(now())
        with self.db.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO bot_handoff_drills(from_bot, to_bot, status, created_at, updated_at) "
                "VALUES(?,?, 'queued', ?, ?)",
                (from_bot, to_bot, ts, ts),
            )
            did = int(cur.lastrowid)
        return {"id": did, "drill_id": did, "from_bot": from_bot, "to_bot": to_bot, "status": "queued"}

    def pop_queued_drill(self, from_bot: str) -> dict | None:
        """Atomically claim the next queued drill for from_bot in one transaction so it runs at most once."""
        if not self.is_enabled():
            return None
        ts = iso(now())
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM bot_handoff_drills WHERE from_bot=? AND status='queued' ORDER BY id LIMIT 1",
                (from_bot,),
            ).fetchone()
            if not row:
                return None
            cur = conn.execute(
                "UPDATE bot_handoff_drills SET status='running', updated_at=? WHERE id=? AND status='queued'",
                (ts, row["id"]),
            )
            if cur.rowcount != 1:
                return None
            claimed = conn.execute(
                "SELECT * FROM bot_handoff_drills WHERE id=?", (row["id"],)
            ).fetchone()
        return dict(claimed) if claimed else None

    def list_drills(self, *, limit: int = 10) -> list[dict]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM bot_handoff_drills ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def cleanup_leftover_drills_once(self) -> dict:
        """One-time post-deploy cleanup for leftover is_drill=1 offers, active_work rows, and files."""
        key = "drill_cleanup_20261226_v1"
        ts = iso(now())
        removed_files = 0
        with self.db.transaction() as conn:
            done = conn.execute(
                "SELECT value FROM bot_handoff_settings WHERE key=?", (key,)
            ).fetchone()
            if done and done["value"] == "done":
                return {"ran": False, "handoffs": 0, "active_work": 0, "drills": 0, "files": 0}
            leftover = conn.execute(
                "SELECT id, branch, artifact_dir FROM bot_handoffs "
                "WHERE is_drill=1 AND (status IN ('offered', 'waiting') OR (status='cancelled' AND mailbox_msg_id IS NULL))"
            ).fetchall()
            for r in leftover:
                hid = int(r["id"])
                adir = (r["artifact_dir"] or "").strip()
                if adir:
                    for ext in ("patch", "bundle"):
                        fpath = Path(adir) / f"handoff-{hid}.{ext}"
                        try:
                            if fpath.is_file():
                                fpath.unlink()
                                removed_files += 1
                        except OSError:
                            pass
                conn.execute("DELETE FROM channel_messages WHERE request_id LIKE ?", (f"handoff-{hid}-%",))
                conn.execute("DELETE FROM channel_messages WHERE request_id LIKE ?", (f"handoff-drill-{hid}-%",))
            cur_h = conn.execute(
                "DELETE FROM bot_handoffs "
                "WHERE is_drill=1 AND (status IN ('offered', 'waiting') OR (status='cancelled' AND mailbox_msg_id IS NULL))"
            )
            cur_w = conn.execute(
                "DELETE FROM active_work WHERE repo='drill-handoff-check' AND branch LIKE 'drill/fake-%'"
            )
            cur_d = conn.execute(
                "UPDATE bot_handoff_drills SET status='failed', error='Cleaned up leftover drill after deploy', updated_at=? "
                "WHERE status IN ('queued', 'running')",
                (ts,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO bot_handoff_settings(key, value) VALUES(?, 'done')",
                (key,),
            )
            out = {
                "ran": True,
                "handoffs": cur_h.rowcount,
                "active_work": cur_w.rowcount,
                "drills": cur_d.rowcount,
                "files": removed_files,
            }
        if out["handoffs"] or out["active_work"] or out["drills"] or out["files"]:
            log.info(
                "handoff drill cleanup removed handoffs=%d active_work=%d drills=%d files=%d",
                out["handoffs"], out["active_work"], out["drills"], out["files"],
            )
        return out

    def execute_queued_drill(self, drill: dict, *, artifact: WorktreeArtifact | None = None) -> dict:
        """Execute a queued drill via the real path; on ANY error mark drill 'failed' and take back offer + claim."""
        ts = iso(now())
        from_bot, to_bot = drill["from_bot"], drill["to_bot"]
        branch = f"drill/fake-95-{drill['id']}"
        work_id = None
        h = None
        try:
            if not self.is_enabled():
                raise HandoffWorkError("Automatic bot handoffs are turned off.")
            if drill.get("status") == "queued":
                with self.db.transaction() as conn:
                    cur = conn.execute(
                        "UPDATE bot_handoff_drills SET status='running', updated_at=? WHERE id=? AND status='queued'",
                        (ts, drill["id"]),
                    )
                    if cur.rowcount != 1:
                        raise HandoffWorkError("Drill was already taken.")
            if self.is_held(to_bot):
                raise HandoffWorkError(f"Drill receiver {to_bot} is on hold.")
            with self.db.transaction() as conn:
                cur = conn.execute(
                    "INSERT OR REPLACE INTO active_work(bot, repo, branch, goal, paths, worktree, base, thread, updated_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (from_bot, "drill-handoff-check", branch,
                     "Throwaway drill job for automatic handoff check", "[]", "", "0000000", "#540", ts),
                )
                work_id = int(cur.lastrowid)
            h = self.publish_handoff(
                from_bot=from_bot,
                work_id=work_id,
                repo="drill-handoff-check",
                branch=branch,
                goal="Throwaway drill job for automatic handoff check",
                reason="drill:fake_5h_95%",
                state_text="Drill throwaway state (no live pool or hold modified).",
                next_step="Accept and complete the drill handoff.",
                limits_text="Drill only — no live repo changes.",
                provenance="Owner drill",
                artifact=artifact or WorktreeArtifact(patch_text="diff --git a/drill.txt b/drill.txt\n+drill\n"),
                is_drill=True,
                forced_receiver=to_bot,
                require_owner=False,
                deliver_ping=True,
            )
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE bot_handoff_drills SET status='running', handoff_id=?, updated_at=? WHERE id=?",
                    (h["id"], ts, drill["id"]),
                )
            return h
        except Exception as exc:
            err_reason = f"{type(exc).__name__}: {exc}"[:300]
            log.warning(
                "handoff tick error in execute_queued_drill for %s->%s: %s",
                from_bot, to_bot, type(exc).__name__,
            )
            with self.db.transaction() as conn:
                if h is not None and h.get("id") is not None:
                    hid = int(h["id"])
                    conn.execute(
                        "UPDATE bot_handoffs SET status='cancelled', to_bot='', offer_idle_since='', updated_at=? WHERE id=?",
                        (ts, hid),
                    )
                    conn.execute(
                        "INSERT INTO bot_handoff_events(handoff_id, actor, event, detail, created_at) VALUES(?,?,?,?,?)",
                        (hid, from_bot, "drill_failed", type(exc).__name__, ts),
                    )
                    conn.execute("DELETE FROM channel_messages WHERE request_id LIKE ?", (f"handoff-{hid}-%",))
                    conn.execute("DELETE FROM channel_messages WHERE request_id LIKE ?", (f"handoff-drill-{hid}-%",))
                if work_id is not None:
                    conn.execute("DELETE FROM active_work WHERE id=?", (work_id,))
                conn.execute(
                    "DELETE FROM active_work WHERE repo='drill-handoff-check' AND branch=?", (branch,)
                )
                conn.execute(
                    "UPDATE bot_handoff_drills SET status='failed', handoff_id=COALESCE(?, handoff_id), error=?, updated_at=? WHERE id=?",
                    (h["id"] if h else None, err_reason, ts, drill["id"]),
                )
            raise HandoffWorkError(err_reason) from exc

    def run_drill(self, *, from_bot: str = "bot-a", to_bot: str = "bot-b") -> dict:
        """Self-contained drill exercising publish -> mailbox ping -> accept -> complete -> cleanup,
        WITHOUT writing to bot_usage_pools and WITHOUT touching bot_holds.
        """
        drill = self.queue_drill(from_bot=from_bot, to_bot=to_bot)
        h = self.execute_queued_drill(drill)
        self.accept_handoff(h["id"], to_bot, worktree="/tmp/drill-receiver")
        self.complete_handoff(h["id"], to_bot, note="drill completed cleanly")
        ts = iso(now())
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM active_work WHERE repo='drill-handoff-check' AND branch=?", (h["branch"],))
            conn.execute("DELETE FROM channel_messages WHERE request_id LIKE ? OR request_id LIKE ?", (f"handoff-{h['id']}-%", f"handoff-drill-{h['id']}-%"))
            conn.execute(
                "UPDATE bot_handoff_drills SET status='done', updated_at=? WHERE id=?",
                (ts, drill["id"]),
            )
        full = self.get_handoff(h["id"])
        return {"handoff": full, "events": full["events"], "drill_id": drill["id"]}


def _artifact(artifacts: dict | None, worktree: str) -> WorktreeArtifact | None:
    raw = (artifacts or {}).get(worktree)
    if not isinstance(raw, dict):
        return None
    return WorktreeArtifact(**{k: str(raw.get(k) or "") for k in (
        "base_commit", "head_commit", "patch_text", "bundle_b64", "withheld_reason", "commit_log_text")})


def _job_tick(store: BotHandoffStore, board: Any, bot: str, body: dict[str, Any]):
    """Keep what the runner says about its bot, and move on jobs that were waiting. None without a board."""
    from homebase.jobs import Jobs

    said = {k: str(body.get(k) or "")[:200] for k in ("delivery_blocked", "current_model", "current_effort") if k in body}
    if said:
        with store.db.transaction() as conn:
            conn.execute(f"UPDATE bot_runner_state SET {', '.join(f'{k}=?' for k in said)} WHERE bot_handle=?",
                         (*said.values(), bot))
    if board is None:
        return None
    jobs = Jobs(board, holds=store)
    try:
        jobs.tick()
    except Exception as exc:
        log.warning("job tick for %s failed: %s", bot, type(exc).__name__)
    return jobs


def _hand_over(store: BotHandoffStore, jobs, bot: str, handover: dict, artifacts: dict | None) -> list[dict]:
    """The owner gave this bot's step to another one: ask its runner for the files, then save and pass them on."""
    with store.db.connect() as conn:
        names = store.bot_identities(bot, conn=conn)
        slots = ",".join("?" * len(names))
        claims = [dict(r) for r in conn.execute(f"SELECT * FROM active_work WHERE bot IN ({slots})", names)
                  if r["id"] in handover["work_ids"]]
        texts = {r["work_id"]: dict(r) for r in conn.execute(
            "SELECT * FROM bot_handoff_drafts WHERE bot_handle=? AND active=1", (bot,))}
    if artifacts is None and any(c["worktree"] for c in claims):
        live = live_commits()
        return [{"work_id": c["id"], "worktree": c["worktree"], "branch": c["branch"], "base": c["base"] or live.get(c["repo"], "")}
                for c in claims if c["worktree"]]
    saved = None
    for c in claims:
        draft = texts.get(c["id"], {})
        try:
            saved = store.publish_handoff(
                from_bot=bot, work_id=c["id"], repo=c["repo"], branch=c["branch"], goal=c["goal"] or f"Continue {c['branch']}",
                reason="owner_reassigned", state_text=draft.get("state_text", ""), next_step=draft.get("next_step", ""),
                limits_text=draft.get("limits_text", ""), provenance=draft.get("provenance", ""),
                artifact=_artifact(artifacts, c["worktree"]), given_to=store.canonical_bot(handover["new_bot"]))["id"]
        except (ValueError, KeyError) as exc:
            log.warning("files of claim #%s could not be saved for the next bot: %s", c["id"], type(exc).__name__)
    jobs.handed_over(handover["id"], saved)
    return []


def run_handoff_tick(
    store: BotHandoffStore,
    board: Any,
    owner_handle: str,
    bot: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    """Run one handoff tick for a bot (shared by /runner/handoff and the legacy-bot loop)."""
    bot = store.canonical_bot(bot)
    enabled = store.is_enabled()
    held = store.is_held(bot)
    can_prompt = store.can_prompt_bot(bot)
    held_targets = store.held_wake_targets(bot)
    turn_running = bool(body.get("turn_running", False))
    wrapup_sent = bool(body.get("wrapup_sent", False))
    artifacts_in = body.get("artifacts") if isinstance(body.get("artifacts"), dict) else None
    cli = str(body.get("cli") or "")
    login = str(body.get("login") or "")

    rec_out = None
    if isinstance(body.get("reading"), dict):
        rd = body["reading"]
        reading = UsageReading(
            cli=str(rd.get("cli") or cli),
            pct_5h=rd.get("pct_5h"),
            reset_5h=str(rd.get("reset_5h") or ""),
            pct_weekly=rd.get("pct_weekly"),
            reset_weekly=str(rd.get("reset_weekly") or ""),
            model_group=str(rd.get("model_group") or ""),
            status=str(rd.get("status") or "unknown"),
            status_note=str(rd.get("status_note") or ""),
            cutoff=bool(rd.get("cutoff", False)),
            needs_second_check=bool(rd.get("needs_second_check", False)),
        )
        rec_out = store.record_usage(
            bot, reading, cli=cli, login=login,
            is_idle=not turn_running,
            artifact_dir=str(body.get("artifact_dir") or ""),
        )

    jobs = _job_tick(store, board, bot, body)
    op_result = body.get("op_result") if isinstance(body.get("op_result"), dict) else None
    switch_now = jobs.op_result(bot, op_result.get("id"), op_result.get("status"), op_result.get("error", "")) if jobs and op_result else None

    # Check queued drills for this bot (never touches bot_usage_pools or bot_holds; off switch stops drills too)
    drill_published = None
    if enabled and not turn_running:
        drill = store.pop_queued_drill(bot)
        if drill:
            try:
                drill_published = store.execute_queued_drill(drill)
            except Exception as exc:
                log.warning(
                    "handoff tick error in run_handoff_tick.drill for %s: %s",
                    bot, type(exc).__name__,
                )
                drill_published = {"drill_id": drill["id"], "status": "failed", "error": str(exc)}

    # Auto-assign any waiting handoffs if headroom opened up or sender reset
    try:
        auto_assigned = store.try_auto_assign(board=board, owner_handle=owner_handle)
    except Exception as exc:
        log.warning(
            "handoff tick error in run_handoff_tick.auto_assign for %s: %s",
            bot, type(exc).__name__,
        )
        auto_assigned = []

    need_wrapup = False
    wrapup_prompt = ""
    need_capture: list[dict] = []
    published: list[dict] = []

    handover = jobs.open_handover(bot) if jobs and not turn_running else None
    if handover:
        need_capture = _hand_over(store, jobs, bot, handover, artifacts_in)
    elif enabled and not turn_running and rec_out and rec_out.get("should_trigger"):
        # Ensure every fresh active_work claim has a live draft (and stale/released drafts are ignored)
        live_drafts = store.not_changing_hands(store.ensure_drafts_from_active_work(bot))
        if not live_drafts:
            pass
        elif (
            not rec_out["cutoff"]
            and can_prompt
            and not wrapup_sent
            and not store.was_wrapup_sent(rec_out["pool"], rec_out["window_id"], bot)
            and artifacts_in is None
        ):
            store.mark_wrapup_sent(rec_out["pool"], rec_out["window_id"], bot)
            need_wrapup = True
            wrapup_prompt = (
                "Usage limit reached (>=95%). Before handoff, call update_work_draft once with your "
                "current state, next step, and any owner limits, then stop."
            )
        elif artifacts_in is None and any(d.get("worktree") for d in live_drafts):
            live = live_commits()
            need_capture = [
                {"work_id": d["work_id"], "worktree": d["worktree"], "branch": d["branch"],
                 "base": d["base"] or live.get(d["repo"], "")}
                for d in live_drafts if d.get("worktree")
            ]
        else:
            published = store.trigger_pool_handoffs(
                bot,
                window_id=rec_out["window_id"],
                reason=rec_out["reason"],
                capture_fn=lambda wt: _artifact(artifacts_in, wt),
                turn_running=False,
                board=board,
                owner_handle=owner_handle,
            )
            held_targets = store.held_wake_targets(bot)
        if jobs:
            jobs.limit_reached(bot)

    # Log once per offered handoff when the bot's runner cannot type right now
    skip_reason = ""
    if held:
        skip_reason = "bot is on hold"
    elif not can_prompt:
        skip_reason = "bot cannot be prompted (pool full or held)"
    elif turn_running:
        skip_reason = "turn is running"
    if skip_reason:
        for h in store.list_handoffs(status="offered", limit=20):
            if h["to_bot"] == bot:
                key = (int(h["id"]), skip_reason)
                if key not in _LOGGED_OFFER_SKIPS:
                    _LOGGED_OFFER_SKIPS.add(key)
                    log.info("handoff #%d offered to %s not typed yet: %s", int(h["id"]), bot, skip_reason)

    # List incoming artifacts for this bot so runner can save them as files in workspace
    incoming = [
        {"id": h["id"], "has_patch": h["has_patch"], "has_bundle": h["has_bundle"]}
        for h in store.list_handoffs(limit=20)
        if h["to_bot"] == bot and h["status"] in ("offered", "accepted") and (h["has_patch"] or h["has_bundle"])
    ]

    return {
        "enabled": enabled,
        "held": held,
        "can_prompt": can_prompt,
        "wake_held": bool(held_targets["work_ids"]),
        "held_work_ids": held_targets["work_ids"],
        "held_threads": held_targets["threads"],
        "config_error": store.cfg.config_error,
        "need_wrapup": need_wrapup,
        "wrapup_prompt": wrapup_prompt,
        "need_capture": need_capture,
        "published": published,
        "drill_published": drill_published,
        "auto_assigned": auto_assigned,
        "incoming_artifacts": incoming,
        "switch_now": switch_now,
        "pending_op": jobs.next_op(bot) if jobs and can_prompt and not held else None,
    }
