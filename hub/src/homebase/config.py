"""Runtime configuration. Values are read from the environment when Config.from_env() is called."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

PATHS_FILE = "paths.json"  # in ~/.local/state/homebase/<instance> (Config.write_paths_file)
# HOMEBASE_INSTANCE names the hub's paths file: the deployed unit sets its own name (its release env);
# any other run (by hand, tests, another store) gets this one, so it never writes the deployed one's.
DEFAULT_INSTANCE = "adhoc"
INSTANCE_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")


def _private_dir(path: Path) -> bool:
    """PATH is a real directory (not a symlink) owned by this user, not group- or world-writable."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o022


def state_dir(instance: str, create: bool = False) -> Path | None:
    """~/.local/state/homebase/<INSTANCE>, if it, ~/.local/state/homebase and ~/.local/state pass
    _private_dir (CREATE makes them, 0700). A fixed place under $HOME, never $XDG_STATE_HOME, so the
    hub (a systemd unit) and the deploy script (a login shell) always agree on it; durable, unlike
    $XDG_RUNTIME_DIR, which a reboot empties; and one per instance (HOMEBASE_INSTANCE), so another
    hub never writes the deployed one's. Trust boundary: only these three folders are checked; their
    ancestors ($HOME and above) are trusted, as is anything running as this user."""
    home = os.environ.get("HOME", "")
    if not home or not os.path.isabs(home) or not INSTANCE_RE.fullmatch(instance):
        return None
    folders = [Path(home) / ".local" / "state"]
    folders += [folders[0] / "homebase", folders[0] / "homebase" / instance]
    if create:
        for d in (folders[0].parent, *folders):
            if not os.path.lexists(d):
                try:
                    d.mkdir(mode=0o700)
                except FileExistsError:
                    pass
    return folders[-1] if all(_private_dir(d) for d in folders) else None


def read_paths_file(instance: str) -> dict | None:
    """INSTANCE's last good start's paths file (Config.write_paths_file), if present and sound: a
    plain file of ours, mode 0600, in a state_dir() that passes its checks, holding a JSON object
    that names INSTANCE."""
    folder = state_dir(instance)
    if folder is None:
        return None
    try:
        st = os.lstat(folder / PATHS_FILE)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
            return None
        data = json.loads((folder / PATHS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("instance") == instance else None


_recorded = False  # set by Config.write_paths_file once this process's own record is written


def _instance_from_env() -> str:
    raw = os.environ.get("HOMEBASE_INSTANCE", "").strip() or DEFAULT_INSTANCE
    if not INSTANCE_RE.fullmatch(raw):
        raise ValueError(f"HOMEBASE_INSTANCE must be a lowercase name (letters, digits, -), not {raw!r}")
    return raw


def paths_recorded() -> bool:
    """In the hub: this process wrote its own paths file (a successful start), so it may create
    user-scoped data (account libraries and account tokens), which the deploy script's rollback
    check finds through that file. An in-memory flag, never re-read from the file."""
    return _recorded


def process_identity(pid: int | None = None) -> dict:
    """What tells process PID (default: this one) apart from an earlier one with the same number:
    the boot it runs in and its start time (/proc/<pid>/stat, field 22, in clock ticks since boot).
    Raises OSError if there's no such process (or no /proc)."""
    pid = os.getpid() if pid is None else pid
    stat_line = Path(f"/proc/{pid}/stat").read_text()
    start = int(stat_line[stat_line.rindex(")") + 2:].split()[19])  # fields after the name start at 3
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return {"pid": pid, "boot_id": boot, "start_time": start}


DEFAULT_BIND_HOST = "127.0.0.1"  # local only; reaching it from elsewhere is opt-in
DEFAULT_BIND_PORT = 8080
DEFAULT_ALLOWED_HOSTS = "127.0.0.1,localhost"
COOKIE_NAME = "homebase_session"
SESSION_TTL_SEC = 14 * 24 * 3600

# scrypt parameters. Stored implicitly (fixed for now); 4-digit PINs are a
# 10k search space, so a slow KDF is what makes offline guessing expensive
# if the database file ever leaks. n=2**14 is ~50-100ms per hash.
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 64
SALT_LEN = 16

MAX_USER_FAILURES = 5
USER_BACKOFF_BASE_SEC = 30
USER_BACKOFF_CAP_SEC = 900
MAX_IP_FAILURES = 20
IP_WINDOW_SEC = 600
IP_LOCK_SEC = 600

# No model until one is configured: Ask stays off. Any OpenAI-compatible chat/completions URL works
# (Ollama: http://127.0.0.1:11434/v1/chat/completions).
DEFAULT_LLM_URL = ""
DEFAULT_LLM_KEY_FILE = Path.home() / ".config" / "homebase" / "llm_api_key"  # optional (Ollama needs none)
DEFAULT_LLM_MODEL = ""
DEFAULT_LLM_TIMEOUT_SEC = 300.0
# The Ask panel's API backend (Gemini, OpenAI, or xAI). Separate from the local gateway key.
DEFAULT_API_SETTINGS = Path.home() / ".config" / "homebase" / "chat_api.json"


def _path_from_env(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    return Path(raw).expanduser().resolve() if raw else default


def _parse_egress_uid(raw: str) -> int | None:
    # A single UID, exactly as older releases parse it with int(): never a comma list, so a
    # rollback to an older hub release can always read local.env.
    raw = raw.strip()
    return int(raw) if raw else None


def _optional_path_from_env(name: str) -> Path | None:
    raw = os.environ.get(name)
    if not raw or not raw.strip():
        return None
    return Path(raw).expanduser().resolve()


def _networks(raw: str) -> tuple:
    """Comma-separated IPs or CIDRs, e.g. 127.0.0.1,::1 for a reverse proxy on the same machine."""
    import ipaddress

    return tuple(ipaddress.ip_network(part.strip(), strict=False) for part in raw.split(",") if part.strip())


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    bind_host: str
    bind_port: int
    allowed_hosts: frozenset[str]
    data_dir: Path
    tools_dir: Path
    repo_root: Path
    session_ttl_sec: int = SESSION_TTL_SEC
    max_user_failures: int = MAX_USER_FAILURES
    user_backoff_base_sec: int = USER_BACKOFF_BASE_SEC
    user_backoff_cap_sec: int = USER_BACKOFF_CAP_SEC
    max_ip_failures: int = MAX_IP_FAILURES
    ip_window_sec: int = IP_WINDOW_SEC
    ip_lock_sec: int = IP_LOCK_SEC
    llm_url: str = DEFAULT_LLM_URL
    llm_key_file: Path = DEFAULT_LLM_KEY_FILE
    llm_model: str = DEFAULT_LLM_MODEL
    llm_timeout_sec: float = DEFAULT_LLM_TIMEOUT_SEC
    api_settings_path: Path = DEFAULT_API_SETTINGS
    tools_extra_dirs: tuple[Path, ...] = ()
    # Plugin modules (homebase.plugins); None = HOMEBASE_PLUGINS.
    plugins: tuple[str, ...] | None = None
    tls_cert: Path | None = None
    tls_key: Path | None = None
    tls_port: int = 443
    tls_hostnames: frozenset[str] = frozenset()
    tls_bind: str | None = None
    tls_proxy_protocol: bool = False
    notes_dir: Path | None = None
    # Storage each non-admin account may use in its own Materials library (MB); admins are exempt.
    materials_quota_mb: int = 1024
    mcp_public_url: str | None = None
    # The owner's own instructions for agents, added after the built-in ones (read on each connect).
    agent_instructions_file: Path | None = None
    chat_off_flag: Path | None = None  # another flag file that turns chat off (HOMEBASE_CHAT_OFF_FLAG)
    trusted_proxies: tuple = ()  # networks whose forwarded headers are believed (HOMEBASE_TRUSTED_PROXIES)
    owner_handle: str = field(default_factory=lambda: os.environ.get("HOMEBASE_OWNER_HANDLE", "owner").strip().lower() or "owner")
    instance: str = DEFAULT_INSTANCE  # names its paths file (HOMEBASE_INSTANCE; state_dir)
    mcp_on: bool = False
    mcp_bind: str = "127.0.0.1"
    mcp_port: int = 8811
    mcp_owner_login: str | None = None
    # Private hosts (host:port as clients send it) that may reach /mcp with a bearer token.
    mcp_extra_hosts: tuple[str, ...] = ()
    # Old public hosts (e.g. the :10000 Funnel door) that still serve /mcp to bearer tokens,
    # Funnel included, so existing connectors keep working after the public URL moves.
    mcp_alias_hosts: tuple[str, ...] = ()
    # Opt-in JSONL audit of tool calls with their arguments (mcp_audit.py); None = off.
    mcp_audit_log: Path | None = None
    mcp_audit_max_bytes: int = 5 * 1024 * 1024
    # Sliding 60 s windows on the MCP listener; 0 turns a limit off.
    mcp_rate_token_per_min: int = 600
    mcp_rate_ip_per_min: int = 1200
    mcp_rate_auth_per_min: int = 30
    # Write-tool calls (board posts) per token per minute.
    board_rate_posts_per_min: int = 60
    # Socket door for agents on homebox running as their own Unix users (mcp_server.py); None = off.
    # Its folder should be group agents, setgid, so the socket gets that group (mode 0660).
    mcp_socket: Path | None = None
    # The Unix user(s) of the agents' download proxy, the only callers of POST /egress/check.
    egress_uid: int | None = None
    # The Unix user of the per-bot download proxies for bots connected from /bots (HOMEBASE_BOT_EGRESS_UID).
    # Older releases ignore this variable.
    bot_egress_uid: int | None = None
    # Directory holding base.toml for managed local bots.
    bot_base_dir: Path = Path("/etc/homebase-bots")
    # Folders a connected bot must not see (HOMEBASE_BOT_HIDDEN_PATHS, colon separated). The Bots page checks them, unless
    # bot_base_dir has an access.toml: then every bot has the one access described there.
    bot_hidden_paths: tuple[str, ...] = ()
    # Folder with the repos agents work in (HOMEBASE_WORK_ROOT), so the work list can see which branches still exist.
    work_root: Path | None = None
    handoff_config_file: Path | None = None
    # Where the owner decides approvals, named on the OAuth connect page.
    approvals_url: str = "homebase's Approvals page (/approvals)"
    # The hub's own address as other hosts link to it (e.g. https://hub.example.org), so a connector
    # signing in on the MCP host can send a hub account to sign in here; None = no such links.
    hub_url: str | None = None
    # approverd's socket: agents' proposals, run only with the owner's code (approverd_client.py).
    approverd_socket: Path = Path("/run/approverd/approverd.sock")

    @classmethod
    def from_env(cls) -> Config:
        repo = Path(__file__).resolve().parents[2]
        xdg = os.environ.get("XDG_DATA_HOME")
        default_data = (Path(xdg) if xdg else Path.home() / ".local" / "share") / "homebase"
        data_dir = _path_from_env("HOMEBASE_DATA_DIR", default_data)
        hosts = os.environ.get("HOMEBASE_ALLOWED_HOSTS", DEFAULT_ALLOWED_HOSTS)
        extra_raw = os.environ.get("HOMEBASE_TOOLS_EXTRA_DIR")
        if extra_raw:
            extra_dirs = tuple(Path(part).expanduser().resolve() for part in extra_raw.split(",") if part.strip())
        else:
            extra_dirs = (data_dir / "tool_content",)
            # Keep finding tools installed under the old default when the data dir was overridden.
            if data_dir != default_data:
                extra_dirs += (default_data / "tool_content",)
        tls_hosts = os.environ.get("HOMEBASE_TLS_HOSTNAMES", "")
        tls_bind_raw = os.environ.get("HOMEBASE_TLS_BIND", "").strip()
        return cls(
            bind_host=os.environ.get("HOMEBASE_BIND", DEFAULT_BIND_HOST),
            bind_port=int(os.environ.get("HOMEBASE_PORT", str(DEFAULT_BIND_PORT))),
            allowed_hosts=frozenset(h.strip() for h in hosts.split(",") if h.strip()),
            data_dir=data_dir,
            tools_dir=_path_from_env("HOMEBASE_TOOLS_DIR", repo / "tools"),
            repo_root=repo,
            llm_url=os.environ.get("HOMEBASE_LLM_URL", DEFAULT_LLM_URL),
            llm_key_file=_path_from_env("HOMEBASE_LLM_KEY_FILE", DEFAULT_LLM_KEY_FILE),
            llm_model=os.environ.get("HOMEBASE_LLM_MODEL", DEFAULT_LLM_MODEL),
            llm_timeout_sec=float(os.environ.get("HOMEBASE_LLM_TIMEOUT_SEC", str(DEFAULT_LLM_TIMEOUT_SEC))),
            api_settings_path=_path_from_env("HOMEBASE_API_SETTINGS", DEFAULT_API_SETTINGS),
            tools_extra_dirs=extra_dirs,
            tls_cert=_optional_path_from_env("HOMEBASE_TLS_CERT"),
            tls_key=_optional_path_from_env("HOMEBASE_TLS_KEY"),
            tls_port=int(os.environ.get("HOMEBASE_TLS_PORT", "443")),
            tls_hostnames=frozenset(h.strip() for h in tls_hosts.split(",") if h.strip()),
            tls_bind=tls_bind_raw or None,
            tls_proxy_protocol=_env_flag("HOMEBASE_TLS_PROXY_PROTOCOL"),
            notes_dir=_optional_path_from_env("HOMEBASE_NOTES_DIR"),
            materials_quota_mb=int(os.environ.get("HOMEBASE_MATERIALS_QUOTA_MB", "1024")),
            mcp_public_url=os.environ.get("HOMEBASE_MCP_PUBLIC_URL", "").strip().rstrip("/") or None,
            agent_instructions_file=_optional_path_from_env("HOMEBASE_AGENT_INSTRUCTIONS"),
            chat_off_flag=_optional_path_from_env("HOMEBASE_CHAT_OFF_FLAG"),
            trusted_proxies=_networks(os.environ.get("HOMEBASE_TRUSTED_PROXIES", "")),
            owner_handle=os.environ.get("HOMEBASE_OWNER_HANDLE", "owner").strip().lower() or "owner",
            instance=_instance_from_env(),
            mcp_on=_env_flag("HOMEBASE_MCP"),
            mcp_bind=os.environ.get("HOMEBASE_MCP_BIND", "127.0.0.1"),
            mcp_port=int(os.environ.get("HOMEBASE_MCP_PORT", "8811")),
            mcp_owner_login=os.environ.get("HOMEBASE_MCP_OWNER_LOGIN", "").strip() or None,
            mcp_extra_hosts=tuple(
                h.strip() for h in os.environ.get("HOMEBASE_MCP_EXTRA_HOSTS", "").split(",") if h.strip()
            ),
            mcp_alias_hosts=tuple(
                h.strip() for h in os.environ.get("HOMEBASE_MCP_ALIAS_HOSTS", "").split(",") if h.strip()
            ),
            mcp_audit_log=_optional_path_from_env("HOMEBASE_MCP_AUDIT_LOG"),
            mcp_audit_max_bytes=int(os.environ.get("HOMEBASE_MCP_AUDIT_MAX_BYTES", str(5 * 1024 * 1024))),
            mcp_rate_token_per_min=int(os.environ.get("HOMEBASE_MCP_RATE_TOKEN_PER_MIN", "600")),
            mcp_rate_ip_per_min=int(os.environ.get("HOMEBASE_MCP_RATE_IP_PER_MIN", "1200")),
            mcp_rate_auth_per_min=int(os.environ.get("HOMEBASE_MCP_RATE_AUTH_PER_MIN", "30")),
            board_rate_posts_per_min=int(os.environ.get("HOMEBASE_BOARD_RATE_PER_MIN", "60")),
            mcp_socket=_optional_path_from_env("HOMEBASE_MCP_SOCKET"),
            egress_uid=_parse_egress_uid(os.environ.get("HOMEBASE_EGRESS_UID", "")),
            bot_egress_uid=_parse_egress_uid(os.environ.get("HOMEBASE_BOT_EGRESS_UID", "")),
            bot_base_dir=_optional_path_from_env("HOMEBASE_BOT_BASE_DIR") or Path("/etc/homebase-bots"),
            work_root=_optional_path_from_env("HOMEBASE_WORK_ROOT"),
            handoff_config_file=Path(os.environ["HOMEBASE_BOT_HANDOFFS_CONFIG"]).expanduser().resolve() if os.environ.get("HOMEBASE_BOT_HANDOFFS_CONFIG") else None,
            bot_hidden_paths=tuple(p for p in os.environ.get("HOMEBASE_BOT_HIDDEN_PATHS", "").split(":") if p),
            approvals_url=os.environ.get("HOMEBASE_APPROVALS_URL", "").strip() or "homebase's Approvals page (/approvals)",
            hub_url=os.environ.get("HOMEBASE_HUB_URL", "").strip().rstrip("/") or None,
            approverd_socket=_optional_path_from_env("HOMEBASE_APPROVERD_SOCKET") or Path("/run/approverd/approverd.sock"),
        )

    @property
    def allowed_egress_uids(self) -> frozenset[int]:
        uids = set()
        if self.egress_uid is not None:
            uids.add(self.egress_uid)
        if self.bot_egress_uid is not None:
            uids.add(self.bot_egress_uid)
        return frozenset(uids)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "hub.db"

    def resolved_paths(self) -> dict[str, str]:
        """Where this hub keeps its data, fully resolved: what the running hub writes to its
        paths file (write_paths_file) and what admin commands use, from this one place."""
        return {
            "data_dir": str(self.data_dir.resolve()),
            "db_path": str(self.db_path.resolve()),
            "notes_root": str(self.notes_root.resolve()),
            "lock_path": str(self.hub_lock_path.resolve()),
        }

    def write_paths_file(self, identity: dict | None = None) -> Path | None:
        """Once the hub has started (every listener up): ~/.local/state/homebase/paths.json, mode
        0600, with this process's identity (process_identity: pid, boot id, start time; IDENTITY
        replaces it, for tests and tools only, and then paths_recorded stays as it is), the time
        and resolved_paths(), so the deploy script's rollback check
        and admin commands use the paths the hub really uses. Kept when the hub stops: it is the
        last good start's, which a rollback after a failed start relies on, and its absence means
        no release that records it has ever started here. Written through an exclusively created,
        randomly named temp file in a folder checked to be ours (state_dir). None if there is no
        usable folder. Another process running as the same user could still replace it: out of scope."""
        global _recorded
        own = identity is None
        identity = process_identity() if own else identity
        folder = state_dir(self.instance, create=True)
        if folder is None:
            return None
        fd, tmp = tempfile.mkstemp(prefix=".paths.", suffix=".tmp", dir=folder)  # O_EXCL, mode 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump({"instance": self.instance, **identity, "written": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                           **self.resolved_paths()}, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, folder / PATHS_FILE)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        dir_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)  # the rename itself survives a crash
        finally:
            os.close(dir_fd)
        if own:
            _recorded = True
        return folder / PATHS_FILE

    def verified_paths(self) -> dict | None:
        """For admin commands: the hub's last good start's paths file, if it names exactly the paths
        this Config resolves to; else None."""
        data = read_paths_file(self.instance)
        mine = self.resolved_paths()
        return data if data is not None and all(data.get(k) == v for k, v in mine.items()) else None

    @property
    def hub_instance_lock_path(self) -> Path:
        """Held exclusively by the running hub (db.hub_lock), next to hub_lock_path: one hub per
        Materials folder."""
        return self.notes_root / ".hub.instance.lock"

    @property
    def hub_lock_path(self) -> Path:
        """Held shared by the running hub for its whole life (db.hub_lock), and exclusively by admin
        commands that change what the hub changes, which refuse while the hub runs. It lives with the shared store (the
        Materials folder, whose dotfiles the hub ignores), so the hub, admin commands and the
        deploy script's rollback check contend on one lock even if their data folders differ."""
        return self.notes_root / ".hub.lock"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

    def user_tool_dir(self, user_id: int, tool_id: str) -> Path:
        return self.data_dir / "users" / str(user_id) / tool_id

    @property
    def tls_enabled(self) -> bool:
        return self.tls_cert is not None and self.tls_key is not None

    @property
    def notes_root(self) -> Path:
        return self.notes_dir or self.data_dir / "notes"

    @property
    def notes_cache_dir(self) -> Path:
        return self.data_dir / "notes_cache"

    @property
    def mcp_enabled(self) -> bool:
        """The MCP server is off unless HOMEBASE_MCP=1 (or a public MCP URL is configured)."""
        return self.mcp_on or bool(self.mcp_public_url)
