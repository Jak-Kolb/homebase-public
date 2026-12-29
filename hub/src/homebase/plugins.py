"""Plugins: extend homebase without changing its code.

A plugin is an importable Python module named in HOMEBASE_PLUGINS (comma-separated, loaded in that
order) that defines ``register(reg: Registry) -> None``. It can use four hooks:

1. MCP tools and scopes: ``reg.add_scope(name, description)`` then ``reg.add_mcp_tools(tools)``
   (a list of mcp_tools.McpTool). Every tool needs one known scope; agents see only their scopes'
   tools.
2. Web routes and navigation: ``reg.add_routes(fn)`` (fn(app) adds routes to the web app),
   ``reg.add_mcp_routes(fn)`` (the same for the MCP app) and ``reg.add_nav(label, href)`` for a
   tab: a menu link, and an access area the admin can give other accounts on the Access page
   (tabs.py). Until then only the admin may open href, anything under it, or the extra ``paths``;
   the core enforces that on every request. ``admin_only=False`` makes a plain link for everyone.
3. Doors and identity, for the MCP app: ``reg.add_door(name, description, resolver)``, where
   resolver(request) returns True when a request came through that door; ``reg.add_bearer(fn)``,
   where fn(request, token) returns a caller id such as "oauth:<client>" or None; and
   ``reg.add_peer_identity(fn)``, where fn(request) returns (caller, door, ip) for a transport-level
   identity (e.g. a Unix socket peer) or None.
4. Startup and background tasks: ``reg.on_startup(fn)`` and ``reg.on_mcp_startup(fn)``; fn(app) is
   called when that app is built and may add aiohttp on_startup/cleanup_ctx handlers.

The registry is built once per process (``load``). Scopes and doors a plugin adds are merged into
api_tokens.SCOPES and api_tokens.DOORS, so the admin CLI and token checks know them too.
"""

from __future__ import annotations

import importlib
import os
from collections.abc import Callable
from dataclasses import dataclass, field

ENV = "HOMEBASE_PLUGINS"


@dataclass(frozen=True)
class NavLink:
    label: str
    href: str
    admin_only: bool = True  # True: a tab gated by its access area; False: a link for every account
    area: str = ""  # the area id (default: href's first segment)
    paths: tuple[str, ...] = ()  # more URL prefixes the tab owns, e.g. its /api/... routes


@dataclass
class Registry:
    names: tuple[str, ...] = ()
    scopes: dict[str, str] = field(default_factory=dict)
    opt_in_scopes: set[str] = field(default_factory=set)
    instructions: list[tuple[str, str]] = field(default_factory=list)
    mcp_tools: list = field(default_factory=list)
    routes: list[Callable] = field(default_factory=list)
    mcp_routes: list[Callable] = field(default_factory=list)
    nav: list[NavLink] = field(default_factory=list)
    doors: dict[str, tuple[str, Callable]] = field(default_factory=dict)
    bearers: list[Callable] = field(default_factory=list)
    peer_identities: list[Callable] = field(default_factory=list)
    mcp_guards: list[Callable] = field(default_factory=list)
    mcp_unauthorized: Callable | None = None
    new_token_doors: tuple[str, ...] | None = None
    web_guards: list[Callable] = field(default_factory=list)
    sites: list[Callable] = field(default_factory=list)
    startup: list[Callable] = field(default_factory=list)
    mcp_startup: list[Callable] = field(default_factory=list)
    text_checks: list[Callable] = field(default_factory=list)
    attach_sources: list[Callable] = field(default_factory=list)
    deploy_lock: Callable | None = None
    live_commits: Callable | None = None

    def add_scope(self, name: str, description: str, instructions: str = "", *, include_in_all: bool = True) -> None:
        """A new MCP scope; instructions (optional) go to agents holding it, in MCP initialize."""
        self.scopes[name] = description
        if not include_in_all:
            self.opt_in_scopes.add(name)
        if instructions:
            self.instructions.append((name, instructions))

    def add_mcp_tools(self, tools) -> None:
        self.mcp_tools.extend(tools)

    def add_routes(self, fn: Callable) -> None:
        self.routes.append(fn)

    def add_mcp_routes(self, fn: Callable) -> None:
        self.mcp_routes.append(fn)

    def add_nav(self, label: str, href: str, admin_only: bool = True, *, area: str = "",
                paths: tuple[str, ...] = ()) -> None:
        self.nav.append(NavLink(label, href, admin_only, area, tuple(paths)))

    def add_door(self, name: str, description: str, resolver: Callable) -> None:
        self.doors[name] = (description, resolver)

    def add_bearer(self, fn: Callable) -> None:
        self.bearers.append(fn)

    def add_peer_identity(self, fn: Callable) -> None:
        self.peer_identities.append(fn)

    def add_mcp_guard(self, fn: Callable) -> None:
        """fn(request, host_kind) runs on every MCP request after the Host check (host_kind: public,
        private, alias or socket) and may raise an aiohttp HTTP error to refuse it."""
        self.mcp_guards.append(fn)

    def set_mcp_unauthorized(self, fn: Callable) -> None:
        """fn(request) builds the 401 for an MCP request without a valid token (e.g. an OAuth
        challenge). Without one, a plain Bearer challenge is sent."""
        self.mcp_unauthorized = fn

    def set_new_token_doors(self, doors: tuple[str, ...]) -> None:
        """The doors a newly created agent token may use (core default: loopback)."""
        self.new_token_doors = tuple(doors)

    def add_web_guard(self, fn: Callable) -> None:
        """fn(request, cfg) runs on every web request after the Host check; it may raise an aiohttp
        HTTP exception (e.g. a redirect)."""
        self.web_guards.append(fn)

    def add_sites(self, fn: Callable) -> None:
        """async fn(runner, cfg) -> list of URLs: start extra listeners for the web app (e.g. TLS)
        when the hub is run with the homebase command."""
        self.sites.append(fn)

    def on_startup(self, fn: Callable) -> None:
        self.startup.append(fn)

    def on_mcp_startup(self, fn: Callable) -> None:
        self.mcp_startup.append(fn)

    def add_text_check(self, fn: Callable) -> None:
        """fn(text) -> a reason to refuse it (one sentence), or None. Runs on text agents save in the
        session-handoff store (handoffs.py), after the credential check."""
        self.text_checks.append(fn)

    def set_deploy_lock(self, fn: Callable) -> None:
        """fn() -> {"locked": bool, "reason": str}: whether only the owner can change what gets deployed."""
        self.deploy_lock = fn

    def set_live_commits(self, fn: Callable) -> None:
        """fn() -> {repo: full commit} of the release that is running now. Empty when it cannot be read."""
        self.live_commits = fn

    def add_attach_source(self, fn: Callable) -> None:
        """fn() -> rows the owner can attach to: handle, state (running or stopped), and argv."""
        self.attach_sources.append(fn)


_LOADED: dict[tuple[str, ...], Registry] = {}
ACTIVE: Registry | None = None  # the registry the running app was built with


def names_from_env() -> tuple[str, ...]:
    return tuple(n.strip() for n in os.environ.get(ENV, "").split(",") if n.strip())


def active() -> Registry:
    """The registry of the app that is running (or HOMEBASE_PLUGINS' when none was built yet)."""
    return ACTIVE or load()


def load(names: tuple[str, ...] | None = None, *, activate: bool = False) -> Registry:
    """The registry for these plugin modules (default: HOMEBASE_PLUGINS), built once per process."""
    global ACTIVE
    names = names_from_env() if names is None else tuple(names)
    if names in _LOADED:
        if activate:
            ACTIVE = _LOADED[names]
        return _LOADED[names]
    reg = Registry(names=names)
    for name in names:
        module = importlib.import_module(name)
        register = getattr(module, "register", None)
        if register is None:
            raise ValueError(f"plugin {name} has no register(reg) function")
        register(reg)
    _LOADED[names] = reg
    if activate:
        ACTIVE = reg
    return reg
