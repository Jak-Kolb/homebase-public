"""Runtime configuration. Values are read from the environment when Config.from_env() is called."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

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
    mcp_public_url: str | None = None
    # The owner's own instructions for agents, added after the built-in ones (read on each connect).
    agent_instructions_file: Path | None = None
    chat_off_flag: Path | None = None  # another flag file that turns chat off (HOMEBASE_CHAT_OFF_FLAG)
    trusted_proxies: tuple = ()  # networks whose forwarded headers are believed (HOMEBASE_TRUSTED_PROXIES)
    owner_handle: str = field(default_factory=lambda: os.environ.get("HOMEBASE_OWNER_HANDLE", "owner").strip().lower() or "owner")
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
    # The Unix user of the agents' download proxy, the only caller of POST /egress/check.
    egress_uid: int | None = None
    # Where the owner decides approvals, named on the OAuth connect page.
    approvals_url: str = "homebase's Approvals page (/approvals)"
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
            mcp_public_url=os.environ.get("HOMEBASE_MCP_PUBLIC_URL", "").strip().rstrip("/") or None,
            agent_instructions_file=_optional_path_from_env("HOMEBASE_AGENT_INSTRUCTIONS"),
            chat_off_flag=_optional_path_from_env("HOMEBASE_CHAT_OFF_FLAG"),
            trusted_proxies=_networks(os.environ.get("HOMEBASE_TRUSTED_PROXIES", "")),
            owner_handle=os.environ.get("HOMEBASE_OWNER_HANDLE", "owner").strip().lower() or "owner",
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
            egress_uid=int(os.environ["HOMEBASE_EGRESS_UID"]) if os.environ.get("HOMEBASE_EGRESS_UID", "").strip() else None,
            approvals_url=os.environ.get("HOMEBASE_APPROVALS_URL", "").strip() or "homebase's Approvals page (/approvals)",
            approverd_socket=_optional_path_from_env("HOMEBASE_APPROVERD_SOCKET") or Path("/run/approverd/approverd.sock"),
        )

    @property
    def db_path(self) -> Path:
        return self.data_dir / "hub.db"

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
