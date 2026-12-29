"""The hub's tabs and access areas: one list read by the side menu, the Access page, invites, the
admin CLI and the route guards, so a new tab needs no hand edits anywhere else.

An area is something the admin can give an account. Most are tabs (a menu link); a few, like
"tools" and "ask", have no tab of their own. Every area starts closed to every account but the
admin's. A tab that is not grantable (Approvals, Access, Bots) stays the admin's alone: it is listed
on the Access page so the list is complete, but it can't be turned on for anyone. Of those, Approvals, Bots
and Handoffs are about the hub owner's own bots, so a second admin doesn't have them (owner_only).

Plugins add tabs with ``reg.add_nav(label, href)``. Such a tab becomes an area named after its first
path segment ("/misc" -> "misc"), and the core refuses its href, everything under it and any extra
``paths`` to accounts without the area (see ``guard``), whatever the plugin's own handlers check.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import quote

from aiohttp import web


@dataclass(frozen=True)
class Area:
    id: str
    label: str
    description: str
    href: str = ""  # the menu link; "" for an area without a tab
    grantable: bool = True  # False: the admin's alone
    owner_only: bool = False  # the hub owner's alone: another admin doesn't have it either
    owner_gives: bool = False  # uses the hub owner's own machine: only the owner gives it, to another admin too
    ai: bool = False  # about AI apps and bots, not something to open
    paths: tuple[str, ...] = ()  # URL prefixes the core guard refuses without this area (plugin tabs)
    group: str = ""  # heading in the side menu; "" puts the tab in the top list, as plugin tabs are

    def as_dict(self) -> dict:
        return {"id": self.id, "label": self.label, "description": self.description,
                "grantable": self.grantable, "href": self.href}


# Order is the menu's order (for tabs) and the Access page's column order.
CORE = (
    Area("materials", "Materials", "their own Materials library and its Ask/Tutor panel", "/notes"),
    Area("tools", "Tools", "study tools"),
    Area("ask", "Ask", "the Ask panel inside study tools"),
    Area("approvals", "Approvals", "answering agents' approval requests", "/approvals", grantable=False, owner_only=True, group="Agents"),
    Area("board", "Board", "their own Board and Bot talk", "/board", group="Agents"),
    Area("bots", "Bots", "connecting, starting and stopping bots on this machine", "/bots", grantable=False, owner_only=True, group="Agents"),
    Area("bot_handoffs", "Handoffs", "automatic bot handoffs, account pools, and runtime switch", "/handoffs", grantable=False, owner_only=True, group="Agents"),
    Area("memory", "Memory", "the memory their own bots keep (read-only)", "/memory", group="Agents"),
    Area("access", "Access", "this page: who may open what", "/access", grantable=False, group="Admin"),
    # Switches for a person's AI apps and bots (the Access page shows them as a group of their own).
    Area("ai_apps", "Connect AI apps", "connecting their own AI apps, which work on their own notes, Board, chats and "
         "memory", "/connect", group="Agents", ai=True),
    Area("pc_bot", "Run a bot on my PC", "running one bot of their own on the hub owner's computer (not built yet, so this does nothing so far)", owner_gives=True, ai=True),
    Area("local_model", "Use my local model", "letting their AI apps ask the hub owner's local model", owner_gives=True, ai=True),
)


AREA_ALIASES = MappingProxyType({"handoffs": "memory"})


def canonical_area(area: str) -> str:
    """Map legacy area ids (such as handoffs) onto their current canonical id (memory)."""
    return AREA_ALIASES.get(area, area)


OWNER_ONLY = frozenset(a.id for a in CORE if a.owner_only)
OWNER_GIVES = frozenset(a.id for a in CORE if a.owner_gives)


def menu(user) -> list[Area]:
    """The tabs USER's menu lists. The hub owner's own AI apps and bots are on the Bots page, so Connect AI apps is
    for everyone else."""
    return [a for a in all_areas() if a.href and user.can(a.id) and not (a.id == "ai_apps" and user.is_home)]


def plugin_area(nav) -> Area:
    """The area for a plugin's admin-only menu link (plugins.NavLink)."""
    area_id = nav.area or nav.href.strip("/").split("/")[0]
    if not area_id or not nav.href.startswith("/"):
        raise ValueError(f"plugin tab {nav.label!r} needs an href like /name, not {nav.href!r}")
    return Area(area_id, nav.label, f"the {nav.label} tab", nav.href, paths=(nav.href, *nav.paths))


def all_areas(registry=None) -> tuple[Area, ...]:
    """The core areas, then one per plugin tab (the running app's plugins unless a registry is given)."""
    from homebase import plugins

    reg = registry if registry is not None else plugins.active()
    out = list(CORE)
    seen = {a.id for a in out}
    for nav in reg.nav:
        if not nav.admin_only:  # a link for every signed-in account, not something to grant
            continue
        area = plugin_area(nav)
        if area.id in seen:
            raise ValueError(f"plugin tab {nav.label!r} reuses the area id {area.id!r}; pass area= to add_nav")
        seen.add(area.id)
        out.append(area)
    return tuple(out)


def get(area_id: str) -> Area | None:
    return next((a for a in all_areas() if a.id == area_id), None)


def _covers(prefix: str, path: str) -> bool:
    prefix = prefix.rstrip("/")
    return path == prefix or path.startswith(prefix + "/")


_PARTY_PUBLIC_PATHS = ("/games/join", "/games/join/", "/games/join/ws")
_PARTY_PUBLIC_PREFIX = "/games/party-assets/"


def guard(request: web.Request, user) -> None:
    """Refuse a request under a plugin tab's paths unless the user has that tab: signed out, a page
    goes to sign-in and an API gets 401; signed in without the area, 403."""
    path = request.path
    if path in _PARTY_PUBLIC_PATHS or path.startswith(_PARTY_PUBLIC_PREFIX):
        return
    for area in all_areas():
        if not any(_covers(p, path) for p in area.paths):
            continue
        if user is None:
            if request.method in ("GET", "HEAD") and not path.startswith("/api/"):
                raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
            raise web.HTTPUnauthorized(text=json.dumps({"error": "sign in first"}), content_type="application/json")
        if not user.can(area.id):
            raise web.HTTPForbidden(text=json.dumps({"error": f"no access to {area.label}; ask the owner of this hub"}),
                                    content_type="application/json")
