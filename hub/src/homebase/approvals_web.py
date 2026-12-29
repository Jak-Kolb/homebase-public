"""Approvals page (admin only): connector sign-ins, agents' download-site requests (egress), agents'
permission requests (request_approval), and proposals relayed from approverd. Used by the agent kit; empty until agents are set up."""

from __future__ import annotations

import asyncio
from urllib.parse import quote

from aiohttp import web

from homebase import approverd_client
from homebase.approvals import ApprovalError, ApprovalStore
from homebase import board as board_mod
from homebase.server import CFG, DB, _board_json, current_user, render, require_home

APPROVALS = web.AppKey("approvals", ApprovalStore)

# --------------------------------------------------------------------------- approvals inbox (admin only)


async def page_approvals(request: web.Request) -> web.StreamResponse:
    user = current_user(request)
    if user is None:
        raise web.HTTPFound("/login?next=" + quote(request.rel_url.path_qs, safe=""))
    if not user.is_home:
        raise web.HTTPForbidden(text="Approvals are open to the hub's owner only.")
    return web.Response(
        text=render("approvals.html", user=user),
        content_type="text/html",
    )


async def api_approvals_list(request: web.Request) -> web.Response:
    require_home(request)
    store = request.app[APPROVALS]
    status = request.query.get("status") or None
    items, rules, blocks = await asyncio.to_thread(
        lambda: ([a.public() for a in store.list(status)], store.rules(), [a.public() for a in store.blocks()])
    )
    return web.json_response({"approvals": items, "rules": rules, "blocks": blocks})


async def api_approvals_decide(request: web.Request) -> web.Response:
    require_home(request)
    body = await _board_json(request)
    try:
        approval = await asyncio.to_thread(
            request.app[APPROVALS].decide,
            int(request.match_info["approval_id"]),
            str(body.get("decision") or ""),
            duration=str(body.get("duration") or "day"),
            everyone=body.get("everyone") is True,
            by=board_mod.OWNER,
            note=str(body.get("note") or "") or None,
        )
    except (ApprovalError, ValueError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "approval": approval.public()})


async def api_approvals_rule_edit(request: web.Request) -> web.Response:
    require_home(request)
    body = await _board_json(request)
    try:
        rule = await asyncio.to_thread(
            request.app[APPROVALS].set_rule, str(body.get("host") or ""), str(body.get("agent") or ""),
            str(body.get("duration") or ""), body.get("everyone") is True,
        )
    except ApprovalError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "rule": rule})


async def api_approvals_block_lift(request: web.Request) -> web.Response:
    require_home(request)
    try:
        gone = await asyncio.to_thread(request.app[APPROVALS].lift_block, int(request.match_info["approval_id"]))
    except ValueError:
        return web.json_response({"error": "bad id"}, status=400)
    return web.json_response({"ok": gone}, status=200 if gone else 404)


async def api_approvals_rule_delete(request: web.Request) -> web.Response:
    require_home(request)
    try:
        gone = await asyncio.to_thread(
            request.app[APPROVALS].revoke_rule, request.query.get("host", ""), request.query.get("agent", "")
        )
    except ApprovalError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": gone}, status=200 if gone else 404)


# --------------------------------------------------------------------------- agents' proposals (approverd relay)


async def _approverd(request: web.Request, req: dict) -> dict:
    return await asyncio.to_thread(approverd_client.call, request.app[CFG].approverd_socket, req)


async def api_proposals_list(request: web.Request) -> web.Response:
    """Proposals and switches from approverd; available=false (with why) when it isn't running."""
    require_home(request)
    try:
        listed = await _approverd(request, {"op": "list", "status": request.query.get("status") or None})
        switches = await _approverd(request, {"op": "switches"})
    except approverd_client.Unavailable as exc:
        return web.json_response({"available": False, "error": str(exc), "proposals": [], "switches": []})
    except approverd_client.ApproverdError as exc:
        return web.json_response({"error": str(exc)}, status=502)
    return web.json_response({"available": True, "proposals": listed["proposals"],
                              "switches": switches["switches"], "enrolled": switches["enrolled"]})


async def api_proposals_decide(request: web.Request) -> web.Response:
    """Approve (fingerprint + code; runs the proposal and waits for it) or deny one proposal."""
    require_home(request)
    body = await _board_json(request)
    try:
        pid = int(request.match_info["proposal_id"])
    except ValueError:
        return web.json_response({"error": "bad proposal id"}, status=400)
    if body.get("decision") == "approve":
        req = {"op": "approve", "id": pid, "fingerprint": str(body.get("fingerprint") or ""),
               "code": str(body.get("code") or "")}
    elif body.get("decision") == "deny":
        req = {"op": "deny", "id": pid, "note": str(body.get("note") or "")}
    else:
        return web.json_response({"error": "decision must be approve or deny"}, status=400)
    try:
        reply = await _approverd(request, req)
    except approverd_client.ApproverdError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, "proposal": reply["proposal"]})


async def api_proposals_switch(request: web.Request) -> web.Response:
    """Turn proposals off (no code) or on (code) for all, agent:<name> or kind:<kind>."""
    require_home(request)
    body = await _board_json(request)
    try:
        reply = await _approverd(request, {"op": "switch", "scope": str(body.get("scope") or "all"),
                                           "on": body.get("on") is True, "code": str(body.get("code") or "")})
    except approverd_client.ApproverdError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response({"ok": True, **{k: v for k, v in reply.items() if k != "ok"}})




def add_routes(app: web.Application) -> None:
    app[APPROVALS] = ApprovalStore(app[DB])
    app.add_routes(
        [
            web.get("/approvals", page_approvals),
            web.get("/api/approvals", api_approvals_list),
            web.post("/api/approvals/{approval_id}", api_approvals_decide),
            web.delete("/api/approvals/rules", api_approvals_rule_delete),
            web.patch("/api/approvals/rules", api_approvals_rule_edit),
            web.delete("/api/approvals/blocks/{approval_id}", api_approvals_block_lift),
            web.get("/api/proposals", api_proposals_list),
            web.post("/api/proposals/switch", api_proposals_switch),
            web.post("/api/proposals/{proposal_id}", api_proposals_decide),
        ]
    )
