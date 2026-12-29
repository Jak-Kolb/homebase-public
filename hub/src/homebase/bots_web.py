"""The local owner's Connect and Disconnect surface for managed sandbox accounts."""
from __future__ import annotations

import asyncio
import hmac
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from homebase import (approverd_client, bot_access, bot_lifecycle, bot_model_lists, bot_permissions, bot_setup, bots,
                      envfile, mentions)
from homebase.mcp_tools import load_tools
from homebase.work import WorkList

log = logging.getLogger(__name__)
BOT_CONTROLLERS = web.AppKey("bot_controllers", list)
SETUP = web.AppKey("bot_setup", bot_setup.Setup)
# Setup buttons, and what each takes besides the bot. Everything else about a step is fixed in bot_setup.py.
SETUP_ACTIONS = {"install": (), "signin": (), "verify": (), "screen": (), "close": (), "key": ("key",), "code": ("code",)}


def expected_hub_socket(cfg) -> str:
    """The socket the installed sandbox base expects the hub on.

    The installer writes it to hub.env, which belongs to the hub's user; base.toml is readable by root only.
    """
    hub_env = Path(cfg.bot_base_dir) / "hub.env"
    try:
        sock = envfile.parse(hub_env.read_text(encoding="utf-8")).get("HOMEBASE_MCP_SOCKET", "")
    except FileNotFoundError:
        raise ValueError("Install the sandbox base first (agent-env/bot_base.py install).") from None
    except OSError:
        raise ValueError(f"The hub can't read {hub_env}. It should belong to the user the hub runs as.") from None
    if not sock:
        raise ValueError(f"{hub_env} has no HOMEBASE_MCP_SOCKET. Reinstall the sandbox base.")
    return sock


def shared_access(cfg):
    """What every bot on this machine may reach, or None where bots stay strict. Read each time: root may change it."""
    return bot_access.load(Path(cfg.bot_base_dir) / "access.toml")


def _memory_total():
    return next(int(line.split()[1]) * 1024 for line in Path("/proc/meminfo").read_text().splitlines()
                if line.startswith("MemTotal:"))


def _memory_note(access, managed, older):
    """Said when the limits of the bots that run now add up to more than this machine has."""
    def limit(name):
        own = next((b for n, b in access["existing"].items() if name in (n, b["profile"])), {})
        text = own.get("memory_max", access["limits"]["memory_max"])
        return int(text[:-1]) * 1024 ** {"M": 2, "G": 3}[text[-1]]

    used = sum(limit(b["handle"]) for b in managed if b.get("setup", {}).get("steps", {}).get("start") == "done")
    used += sum(limit(b["handle"]) for b in older if b.get("state") == "active")
    total = _memory_total()
    if used <= total:
        return ""
    return (f"The running bots may use up to {round(used / 1024**3)} GB together, "
            f"and this PC has {round(total / 1024**3)} GB.")


def _access_view(cfg, setup, managed, older):
    """For the page: the one access list all bots here share, or None."""
    try:
        access = shared_access(cfg)
    except (ValueError, OSError) as exc:
        return {"error": f"The shared access list can't be used: {exc}"}
    if access is None:
        return None
    return {"scopes": bot_lifecycle.shared_scopes(access), "folders": access["paths"]["work"],
            "reference": access["reference"], "meant": bot_access.meant(access),
            "memory": _memory_note(access, managed, older), "checked": getattr(setup, "checked", {})}


def _work_view(db, cfg, display_map):
    """The agents' shared work list, each entry with what it overlaps."""
    items = WorkList(db, cfg.work_root, display_map)
    return [{**vars(e), "bot": display_map.get(e.bot, e.bot), "overlaps": [] if e.stale else items.warnings(e)}
            for e in items.entries()]


def _mention_maps(app):
    notifier = mentions.load()
    display_map = dict(getattr(notifier, "display", None) or {}) if notifier else {}
    alias_map = {**mentions.DEFAULT_ALIASES, **(getattr(notifier, "aliases", None) or {})} if notifier else dict(mentions.DEFAULT_ALIASES)
    return display_map, alias_map


def owner(request):
    from homebase.server import DB, page_csrf, require_admin

    user = require_admin(request)
    with request.app[DB].connect() as conn:
        row = conn.execute("SELECT user_id FROM setup_owner").fetchone()
    if not row or row[0] != user.id:
        raise web.HTTPForbidden(text="The local setup owner manages bots.")
    csrf = page_csrf(request)
    if not csrf:
        raise web.HTTPForbidden()
    return csrf


async def page(request):
    from homebase.server import _esc, current_user, materials_nav, render, require_admin
    user = current_user(request)
    if user is not None and not user.is_admin and user.can("ai_apps"):  # their own bots are on that page
        raise web.HTTPFound("/connect")
    owner(request)
    user = require_admin(request)
    return web.Response(text=render("bots.html", user=user, username=_esc(user.username), materials=materials_nav(user)),
                        content_type="text/html", charset="utf-8")


async def listing(request):
    from homebase.server import CFG, DB
    csrf = owner(request)
    display_map, alias_map = _mention_maps(request.app)
    managed = await asyncio.to_thread(bot_lifecycle.list_managed, request.app[DB], display_map=display_map)
    reported = await asyncio.to_thread(bots.runner_model_lists, request.app[DB])
    catalog = None
    for row in managed:
        found = reported.get(row["handle"])
        if found:
            row["model_list"] = found
            continue
        # Until this bot's runner reports, offer the CLI list Connect already uses.
        if catalog is None:
            catalog = await asyncio.to_thread(bots.live_catalog, db=request.app[DB])
        fallback = catalog.get(row.get("adapter") or "") or {}
        if fallback.get("models"):
            row["model_list"] = fallback
        else:
            row["list_error"] = "This CLI's model list isn't there yet."
    for row in managed:
        if isinstance(row.get("model_list"), dict):
            row["model_list"] = bot_model_lists.with_short_models(row["model_list"], row.get("model") or "")
            row["model_alias"] = bot_model_lists.match_saved_model(row.get("model") or "", row["model_list"].get("models") or [])
    setup = request.app.get(SETUP)
    if setup is not None:
        for row in managed:
            row["setup"] = await asyncio.to_thread(setup.progress, row)
    existing = await asyncio.to_thread(bot_lifecycle.list_existing, request.app[DB],
                                       display_map=display_map, alias_map=alias_map)
    existing_cli = []
    disconnected_cli = []
    for ctrl in request.app.get(BOT_CONTROLLERS, ()):
        for bot in await asyncio.to_thread(ctrl.list_bots, display_map):
            if bot.get("can_adopt") and not bot.get("disconnected") and hasattr(ctrl, "adopt"):
                try:
                    await asyncio.to_thread(ctrl.adopt, bot["handle"])
                    bot = next(row for row in await asyncio.to_thread(ctrl.list_bots, display_map)
                               if row["handle"] == bot["handle"])
                except (ValueError, OSError):
                    pass
            if bot.get("disconnected"):
                disconnected_cli.append(bot)
            else:
                existing_cli.append(bot)
    for row in existing_cli:
        adapter_list = row.get("model_list") if isinstance(row.get("model_list"), dict) else None
        if adapter_list is None:
            if catalog is None:
                catalog = await asyncio.to_thread(bots.live_catalog, db=request.app[DB])
            adapter_list = catalog.get(row.get("adapter") or "") or {}
        row["model_alias"] = bot_model_lists.match_saved_model(row.get("model") or "", (adapter_list or {}).get("models") or [])
        if isinstance(adapter_list, dict) and adapter_list.get("models"):
            row["model_list"] = bot_model_lists.with_short_models(adapter_list, row.get("model") or "")
    cli_handles = {b["handle"] for b in existing_cli} | {b["handle"] for b in disconnected_cli}
    cloud_bots = [b for b in existing if b["handle"] not in cli_handles]
    access = await asyncio.to_thread(_access_view, request.app[CFG], setup, managed, existing_cli)
    from homebase.bot_handoffs import BotHandoffStore, HandoffConfig
    bh = BotHandoffStore(request.app[DB], config=HandoffConfig.load_safe(request.app[CFG].handoff_config_file))
    holds = await asyncio.to_thread(bh.list_holds)
    pools_list = await asyncio.to_thread(bh.list_pools)
    pools_by_name = {p["pool"]: p for p in pools_list}
    waiting_info = await asyncio.to_thread(_waiting_message_info, request.app[DB])
    lock = await asyncio.to_thread(bot_permissions.lock_state)
    for group in (managed, existing_cli):
        for b in group:
            h = b.get("handle", "")
            if _has_permission_switch(request.app, b):
                b["permissions"] = await asyncio.to_thread(bot_permissions.view, request.app[DB], h, lock)
            b["held"] = await asyncio.to_thread(bh.is_held, h)
            pst = pools_by_name.get(bh.pool_for(h))
            b["usage_status"] = (
                "can't read limit"
                if (not pst or pst.get("stale") or pst["status"] in ("cant_read", "can't read limit", "unknown"))
                else pst["status"]
            )
            b["usage_5h"] = pst["pct_5h"] if pst else None
            b["usage_weekly"] = pst["pct_weekly"] if pst else None
            keys = {k for k in (h, b.get("profile", "")) if k}
            entries = [waiting_info[k] for k in keys if k in waiting_info]
            count = sum(e[0] for e in entries)
            oldest = min((e[1] for e in entries if e[1]), default=None)
            age_s = _waiting_age_seconds(oldest) if count > 0 else 0.0
            b["waiting_messages"] = count
            reason, unsent = (
                await asyncio.to_thread(_waiting_status, request.app, b, age_seconds=age_s)
                if count > 0 else ("", False)
            )
            b["waiting_reason"] = reason
            b["unsent_message"] = unsent
    return web.json_response({
        "handoff_enabled": await asyncio.to_thread(bh.is_enabled),
        "handoff_holds": holds,
        "handoff_pools": pools_list,
        "bots": managed,
        "existing_cli": existing_cli,
        "disconnected_cli": disconnected_cli,
        "cloud_bots": cloud_bots,
        "catalog": await asyncio.to_thread(_connect_catalog, request.app[DB]),
        "sources": {name: {"url": cli["url"], "sites": list(cli["run_hosts"])} for name, cli in bot_setup.CLIS.items()},
        "scopes": [] if access else bot_lifecycle.offered_scopes(),
        "access": access,
        "work": await asyncio.to_thread(_work_view, request.app[DB], request.app[CFG], display_map),
        "csrf": csrf,
    })


_UNSENT_REASONS = frozenset({
    "message is sitting in the box and needs Enter",
    "typed text did not show in composer",
    "Enter was not accepted by composer",
})
UNSENT_THRESHOLD_SECONDS = 60.0


def _waiting_message_info(db) -> dict[str, tuple[int, str | None]]:
    """Pending chat deliveries per recipient: (count, oldest message ISO timestamp), read-only."""
    try:
        from homebase.talk import owner_recipients
        with db.connect() as conn:
            owners = owner_recipients(conn)
            return {
                r["recipient"]: (int(r["n"]), r["oldest"])
                for r in conn.execute(
                    "SELECT d.recipient, count(*) AS n, min(m.created) AS oldest "
                    "FROM talk_delivery d JOIN talk_messages m ON m.id = d.message "
                    "GROUP BY d.recipient"
                )
                if r["recipient"] not in owners
            }
    except sqlite3.OperationalError:
        return {}


def _waiting_age_seconds(oldest_iso: str | None, *, now_dt: datetime | None = None) -> float:
    if not oldest_iso:
        return 0.0
    try:
        dt = datetime.fromisoformat(oldest_iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        ref = now_dt or datetime.now(timezone.utc)
        return max(0.0, (ref - dt).total_seconds())
    except ValueError:
        return 0.0


def _waiting_status(app, bot: dict, *, age_seconds: float = 0.0) -> tuple[str, bool]:
    """(short plain reason why waiting messages have not been delivered, whether a typed-but-unsent message has waited >= 1 min)."""
    raw = _waiting_reason(app, bot)
    if raw in _UNSENT_REASONS and age_seconds >= UNSENT_THRESHOLD_SECONDS:
        mins = max(1, int(age_seconds // 60))
        return f"typed in input box but not sent ({mins}m)", True
    return raw, False


def _waiting_reason(app, bot: dict) -> str:
    """Short, plain reason why waiting messages have not been delivered to this bot yet."""
    if bot.get("held"):
        return "bot is on hold"
    if bot.get("managed"):
        setup = bot.get("setup") or {}
        if (setup.get("steps") or {}).get("start") != "done":
            return "bot is not running"
        if setup.get("wake_note"):
            note = str(setup["wake_note"])
            return "waiting for the text in its box" if note == "composer already has text" else note
        if setup.get("turn_error"):
            return "last turn failed"
        return "waiting for next delivery try"
    if bot.get("state") != "active":
        return "bot is not running"
    ctrl = _find_controller(app, bot.get("handle", ""))
    if ctrl is not None and hasattr(ctrl, "delivery_note"):
        try:
            note = ctrl.delivery_note(bot["handle"])
            if note:
                text = str(note)
                return "waiting for the text in its box" if text == "composer already has text" else text
        except Exception:
            pass
    return "waiting for next delivery try"



def _connect_catalog(db):
    """Connect form lists. Claude Code and Codex use a managed bot's reported list when the shared catalog is empty."""
    import json
    catalog = bots.live_catalog(db=db)
    reported = bots.runner_model_lists(db)
    if not reported:
        return catalog
    adapters = {}
    try:
        with db.connect() as conn:
            for row in conn.execute("SELECT profile, spec FROM bot_enrollments WHERE state='ready'"):
                try:
                    spec = json.loads(row["spec"])
                except (TypeError, json.JSONDecodeError):
                    continue
                adapters[row["profile"]] = spec.get("adapter") or ""
    except Exception:
        return catalog
    for profile, payload in reported.items():
        adapter = adapters.get(profile)
        if adapter not in ("claude", "codex"):
            continue
        if not isinstance(payload, dict) or not payload.get("models"):
            continue
        current = catalog.get(adapter) or {}
        if current.get("models") and current.get("default_model") and (current.get("default_effort") or not payload.get("efforts")):
            continue
        merged = dict(current)
        if not merged.get("models"):
            merged["models"] = list(payload.get("models") or [])
            merged["efforts"] = list(payload.get("efforts") or [])
            merged["efforts_by_model"] = dict(payload.get("efforts_by_model") or {})
        if not merged.get("default_model"):
            merged["default_model"] = payload.get("default_model") or (merged.get("models") or [""])[0]
        if not merged.get("efforts") and payload.get("efforts"):
            merged["efforts"] = list(payload.get("efforts") or [])
            merged["efforts_by_model"] = dict(payload.get("efforts_by_model") or {})
        if not merged.get("default_effort"):
            efforts = merged.get("efforts") or payload.get("efforts") or []
            merged["default_effort"] = payload.get("default_effort") or (efforts[0] if efforts else "")
        merged["list_error"] = ""
        catalog[adapter] = merged
    return {adapter: bot_model_lists.with_short_models(info) if isinstance(info, dict) else info
            for adapter, info in catalog.items()}


def _find_controller(app, handle):
    for ctrl in app.get(BOT_CONTROLLERS, ()):
        if ctrl.handles(handle):
            return ctrl
    return None


def _has_permission_switch(app, bot):
    if bot.get("adapter") not in bot_permissions.bot_runner.PERMISSION_FILES:
        return False
    if bot.get("managed"):
        return True
    return any(hasattr(type(ctrl), "as_bot") and ctrl.handles(bot.get("handle")) for ctrl in app.get(BOT_CONTROLLERS, ()))


def _managed_profile(db, generation):
    return next((b for b in bot_lifecycle.list_managed(db) if b["generation"] == generation), None)


def _check_click(request):
    from homebase.server import origin_ok

    if not origin_ok(request) or not hmac.compare_digest(owner(request), request.headers.get("X-Bot-CSRF", "")):
        raise web.HTTPForbidden(text="Refresh the Bots page and retry.")


def _host_call(cfg):
    return lambda req: approverd_client.call(cfg.approverd_socket, req, timeout=120)


def _refused(exc, fallback):
    known = isinstance(exc, (ValueError, approverd_client.ApproverdError))
    return web.json_response({"error": str(exc) if known else fallback}, status=409)


async def setup_view(request):
    """The setup step or screen that is open for one bot. Read live from its terminal, never stored."""
    owner(request)
    return web.json_response({"open": await asyncio.to_thread(request.app[SETUP].view, request.query.get("bot", ""))})


async def setup_change(request):
    _check_click(request)
    setup, action = request.app[SETUP], request.match_info["action"]
    if action not in SETUP_ACTIONS:
        raise web.HTTPNotFound()
    try:
        args = await request.json()
        extra = SETUP_ACTIONS[action]
        if not isinstance(args, dict) or set(args) != {"bot", *extra} or not isinstance(args["bot"], str):
            raise ValueError("Choose a bot on this page.")
        bot = args["bot"]
        ctrl = _find_controller(request.app, bot)
        if ctrl is not None and action == "signin":
            await asyncio.to_thread(setup.login, bot, *await asyncio.to_thread(ctrl.signin_command, bot))
        elif ctrl is not None and action in {"verify", "screen"}:
            command = getattr(ctrl, action + "_command", None)
            if command is None:
                raise ValueError("This bot was set up outside this page, so that button is not for it.")
            await asyncio.to_thread(setup.watch, bot, action, *await asyncio.to_thread(command, bot))
        elif ctrl is not None and action == "install":
            raise ValueError("This bot was set up outside this page, so that button is not for it.")
        else:
            await asyncio.to_thread(getattr(setup, action), bot, *(args[name] for name in extra))
    except (ValueError, TypeError, approverd_client.ApproverdError, OSError) as exc:
        return _refused(exc, "That step could not start. Check the host and retry.")
    return web.json_response({"ok": True})


def _start_managed(db, call, req):
    """Start or restart a managed bot; its runner applies the permission switch as it comes up."""
    bot = _managed_profile(db, req["generation"])
    if bot is None:
        return call(req)
    bot_permissions.arm(db, bot["handle"])
    try:
        return call(req)
    except BaseException:
        bot_permissions.disarm(db, bot["handle"])
        raise


def switch_managed(db, cfg, profile, model, effort):
    """Save another model or effort for a bot made on this page and restart it. An empty one stays as it is."""
    row = next((b for b in bot_lifecycle.list_managed(db) if b["handle"] == profile and b["state"] == "ready"), None)
    if row is None:
        raise ValueError("this bot's model can't be set here")
    call = _host_call(cfg)
    bot_lifecycle.update_config(db, profile, row["generation"], model or row["model"], effort or row["effort"], call)
    _start_managed(db, call, {"op": "bot_restart", "generation": row["generation"]})


def _with_permissions(db, ctrl, handle, start, *args, **kwargs):
    """Start or restart an older bot, writing its permission settings while it is stopped."""
    if not hasattr(type(ctrl), "as_bot"):
        return start(*args, **kwargs)
    bot_permissions.arm(db, handle)
    try:
        return start(*args, before_start=lambda adapter: bot_permissions.apply_inside(
            db, handle, adapter, lambda argv: ctrl.as_bot(handle, argv)), **kwargs)
    finally:
        bot_permissions.disarm(db, handle)


async def change(request):
    from homebase.mcp_server import owner_instructions
    from homebase.server import CFG, DB

    _check_click(request)
    cfg, db = request.app[CFG], request.app[DB]
    call, setup = _host_call(cfg), request.app.get(SETUP)
    action = request.match_info["action"]
    try:
        args = await request.json()
        if not isinstance(args, dict):
            raise ValueError("Expected a JSON object.")
        if action == "connect":
            if set(args) != {"bots"}:
                raise ValueError("Expected a list of bots.")
            access = shared_access(cfg)
            want_sock = expected_hub_socket(cfg)
            if not cfg.mcp_enabled or not cfg.mcp_socket or str(cfg.mcp_socket) != want_sock:
                raise ValueError(f"The sandbox base needs the local MCP socket enabled at {want_sock}.")
            await asyncio.to_thread(bot_lifecycle.connect, db, args["bots"], owner_instructions(cfg),
                                    load_tools().values(), call, access)
        elif action == "check":
            if args or setup is None:
                raise ValueError("The check takes nothing.")
            return web.json_response({"ok": True, "access": await asyncio.to_thread(setup.check_access)})
        elif action == "clear-work":
            if set(args) != {"id"} or type(args["id"]) is not int:
                raise ValueError("Choose an entry of the work list.")
            await asyncio.to_thread(WorkList(db).clear, args["id"])
        elif action in {"adopt", "release"}:
            ctrl = _find_controller(request.app, args.get("handle"))
            if set(args) != {"handle"} or ctrl is None:
                raise ValueError("Unknown CLI bot.")
            await asyncio.to_thread(getattr(ctrl, action), args["handle"])
        elif action in {"start", "stop"} and "handle" in args:
            ctrl = _find_controller(request.app, args["handle"])
            if set(args) - {"handle", "confirm"} or ctrl is None:
                raise ValueError("Unknown CLI bot.")
            if action == "start":
                await asyncio.to_thread(_with_permissions, db, ctrl, args["handle"], ctrl.start, args["handle"])
            else:
                await asyncio.to_thread(ctrl.stop, args["handle"], confirm=args.get("confirm") is True)
        elif action in {"start", "stop"}:
            if set(args) != {"generation"}:
                raise ValueError("Choose an existing bot.")
            req = {"op": "bot_" + action, "generation": args["generation"]}
            if action == "start":
                await asyncio.to_thread(_start_managed, db, call, req)
            else:
                await asyncio.to_thread(call, req)
            if setup is not None:
                await asyncio.to_thread(setup.started, args["generation"])
        elif action in {"restart", "compact"}:
            confirm = args.get("confirm", False)
            if not isinstance(confirm, bool):
                raise ValueError("confirm must be true or false.")
            keys = set(args) - {"confirm"}
            if keys == {"generation"}:
                req = {"op": "bot_" + action, "generation": args["generation"]}
                if action == "restart" and confirm:
                    req["confirm"] = True
                if action == "restart":
                    await asyncio.to_thread(_start_managed, db, call, req)
                else:
                    await asyncio.to_thread(call, req)
                if action == "restart" and setup is not None:
                    await asyncio.to_thread(setup.started, args["generation"])
            elif keys == {"handle"}:
                ctrl = _find_controller(request.app, args["handle"])
                if ctrl is None:
                    raise ValueError("Unknown CLI bot.")
                if action == "restart":
                    await asyncio.to_thread(_with_permissions, db, ctrl, args["handle"], ctrl.restart, args["handle"],
                                            confirm=confirm)
                else:
                    await asyncio.to_thread(ctrl.compact, args["handle"])
            else:
                raise ValueError("Choose an existing bot.")
        elif action == "config":
            model = args.get("model", "")
            effort = args.get("effort", "")
            if "generation" in args and {"handle", "generation"} <= set(args):
                await asyncio.to_thread(bot_lifecycle.update_config, db, args["handle"], args["generation"],
                                        model, effort, call)
                if setup is not None:
                    await asyncio.to_thread(setup.config_changed, args["generation"])
            elif "handle" in args:
                ctrl = _find_controller(request.app, args["handle"])
                if ctrl is None:
                    raise ValueError("Unknown CLI bot.")
                await asyncio.to_thread(ctrl.update_config, args["handle"], model, effort)
            else:
                raise ValueError("Choose an existing bot.")
        elif action == "scopes":
            if set(args) != {"handle", "scopes"}:
                raise ValueError("Expected handle and scopes.")
            if shared_access(cfg):
                raise ValueError("Every bot on this machine has the same access, so there are no scopes to choose.")
            await asyncio.to_thread(bot_lifecycle.update_scopes, db, args["handle"], args["scopes"])
        elif action == "permissions":
            if set(args) != {"handle", "on"} or not isinstance(args["handle"], str) or not isinstance(args["on"], bool):
                raise ValueError("Expected handle (string) and on (boolean).")
            bot = next((b for b in await asyncio.to_thread(bot_lifecycle.list_managed, db)
                        if b["handle"] == args["handle"]), None)
            if bot is None:
                ctrl = _find_controller(request.app, args["handle"])
                if ctrl is not None:
                    bot = next((b for b in await asyncio.to_thread(ctrl.list_bots, {}) if b["handle"] == args["handle"]), None)
            if bot is None or not _has_permission_switch(request.app, bot):
                raise ValueError("Choose an existing bot.")
            await asyncio.to_thread(bot_permissions.set_switch, db, args["handle"], args["on"])
        elif action == "hold":
            if not isinstance(args.get("handle"), str) or not isinstance(args.get("held"), bool):
                raise ValueError("Expected handle (string) and held (boolean).")
            from homebase.bot_handoffs import BotHandoffStore, HandoffConfig
            await asyncio.to_thread(
                BotHandoffStore(db, config=HandoffConfig.load_safe(cfg.handoff_config_file)).set_held,
                args["handle"], args["held"], reason=str(args.get("reason", "")),
            )
        elif action == "reconnect":
            ctrl = _find_controller(request.app, args.get("handle"))
            if set(args) != {"handle"} or ctrl is None or not hasattr(ctrl, "reconnect"):
                raise ValueError("Choose a disconnected bot.")
            await asyncio.to_thread(ctrl.reconnect, args["handle"])
        elif action == "disconnect":
            if set(args) == {"handle"}:
                ctrl = _find_controller(request.app, args.get("handle"))
                if ctrl is None or not hasattr(ctrl, "disconnect"):
                    raise ValueError("Choose an existing bot to disconnect.")
                await asyncio.to_thread(ctrl.disconnect, args["handle"])
                return web.json_response({"ok": True})
            if set(args) != {"handle", "generation"}:
                raise ValueError("Choose an existing bot to disconnect.")
            if setup is not None:
                await asyncio.to_thread(setup.close, args["generation"])
            await asyncio.to_thread(bot_lifecycle.disconnect, db, args["handle"], args["generation"], call)
        else:
            raise web.HTTPNotFound()
    except (ValueError, TypeError, sqlite3.IntegrityError, approverd_client.ApproverdError, OSError) as exc:
        return _refused(exc, "Enrollment could not finish. Review the host status and retry.")
    return web.json_response({"ok": True})


def routes(app):
    from homebase.server import CFG, DB

    cfg = app[CFG]
    app[SETUP] = bot_setup.Setup(app[DB], _host_call(cfg), hidden=cfg.bot_hidden_paths, access=lambda: shared_access(cfg))

    async def level(app):
        try:
            if access := shared_access(cfg):
                await asyncio.to_thread(bot_lifecycle.level_scopes, app[DB], access)
        except (ValueError, OSError) as exc:
            log.error("the shared access list can't be used: %s", exc)

    app.on_startup.append(level)

    async def close_terminals(app):
        await asyncio.to_thread(app[SETUP].close_all)

    app.on_cleanup.append(close_terminals)
    from homebase import roles
    roles.routes(app)
    app.add_routes([
        web.get("/bots", page),
        web.get("/api/bots", listing),
        web.get("/api/bots/setup", setup_view),
        web.post("/api/bots/setup/{action}", setup_change),
        web.post("/api/bots/{action:connect|disconnect|reconnect|start|stop|restart|compact|config|scopes|adopt|release|check|clear-work|hold|permissions}", change),
    ])
