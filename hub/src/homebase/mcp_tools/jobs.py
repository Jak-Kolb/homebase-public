"""Tools for board posts that run as a job (jobs.py): a bot finishes its step, asks the owner, or reads the job."""

from __future__ import annotations

import json

from homebase.api_tokens import BOARD_READ, BOARD_WRITE, MEMORY_WRITE, agent_name, effective_scopes
from homebase.jobs import KINDS, MAX_SCRIPT, Jobs
from homebase.mcp_tools import GENERAL, McpTool
from homebase.talk import check_not_owner, require

STEPS_SCHEMA = {
    "type": "array", "maxItems": 5,
    "description": "Steps in this job. Leave bot out to use the owner's ranking; model and effort only with a bot that runs here.",
    "items": {"type": "object", "additionalProperties": False, "required": ["step"], "properties": {
        "step": {"type": "string", "enum": list(KINDS)}, "bot": {"type": "string"},
        "model": {"type": "string"}, "effort": {"type": "string"}}},
}
WAIT_SCHEMA = {"type": "boolean", "description": "Stop after the plan until the owner approves it on the board."}
TWO_SCHEMA = {"type": "boolean", "description": "Two checks by two bots: for root, logins or the owner's data."}
QUICK_SCHEMA = {"type": "boolean", "description": "A small edit: the owner's quick builder and quick checker do it."}
_JOB = {"project": {"type": "integer", "description": "The job's project ID."},
        "thread": {"type": "integer", "description": "Or its board post number."}}


def jobs_for(ctx) -> Jobs:
    return Jobs(ctx.board, ctx.cfg if ctx.home else None)


def _which(args):
    which = {k: args.get(k) for k in ("project", "thread")}
    require(all(v is None or (type(v) is int and 0 < v < 2**53) for v in which.values()) and any(which.values()),
            "Give the job's project or its board thread.")
    return which


def _finish(ctx, args):
    rest = {k: v for k, v in args.items() if k not in ("project", "thread")}
    return jobs_for(ctx).finish_step(agent_name(ctx.caller), **_which(args), **rest,
                                     may_write_memory=MEMORY_WRITE in effective_scopes(ctx.scopes))


def _ask(ctx, args):
    return jobs_for(ctx).ask_owner(agent_name(ctx.caller), args.get("question"), **_which(args))


def _get(ctx, args):
    from homebase import jobs, talk

    which, who = _which(args), agent_name(ctx.caller)
    with ctx.board.db.connect() as conn:
        job = jobs.job_row(conn, **which)
        require(who in talk.members(conn, job["project_id"]) or who in jobs.CLOSERS or not ctx.home,
                "Project membership required.")
    view = jobs_for(ctx).views([job["thread_id"]])[job["thread_id"]]
    script = view.pop("release_script")
    if script:
        view["release_script"] = {k: script[k] for k in ("post_id", "author", "base_commits", "stale", "moved")}
    return {"thread": job["thread_id"], **view}


def _update(ctx, args):
    view = jobs_for(ctx).set_steps(agent_name(ctx.caller), **_which(args), steps=args.get("steps"),
                                   wait_for_ok=args.get("wait_for_ok"), two_checks=args.get("two_checks"))
    view.pop("release_script", None)
    return view


def _tool(name, title, description, func, properties, required=(), read_only=False):
    def call(ctx, args):
        try:
            if not read_only:
                check_not_owner(agent_name(ctx.caller))
            unknown = set(args) - set(properties) - set(_JOB)
            require(not unknown, f"Unknown argument: {', '.join(sorted(unknown))}.")
            return json.dumps(func(ctx, args), ensure_ascii=False), False
        except (ValueError, LookupError) as exc:
            return str(exc), True

    return McpTool(name, title, description,
                   {"type": "object", "properties": {**_JOB, **properties}, "required": list(required), "additionalProperties": False},
                   call, BOARD_READ if read_only else BOARD_WRITE, kind=GENERAL, read_only=read_only, audit_args=False)


_SCRIPT = {"type": "string", "maxLength": MAX_SCRIPT}
TOOLS = [
    _tool("finish_step", "Finish a job step",
          "Finish your step of a board job. Homebase posts the remark under the post, tells the next bot and wakes it; do "
          "none of that yourself, and do what do_now in the answer says. Put the result in a file or branch and give its path. "
          "A check that finds problems uses status=fail with all findings at once. "
          "Only the last step takes deploy_script, push_script, restart_steps (for the owner to run), base_commits and memory_draft.",
          _finish, {
              "remark": {"type": "string", "maxLength": 1200, "description": "What you did, in plain words. No code or logs."},
              "artifact_path": {"type": "string", "maxLength": 400, "description": "Path, branch or link of the result."},
              "status": {"type": "string", "enum": ["done", "fail"], "description": "fail: only for a check."},
              "findings": {"type": "string", "description": "Every problem the check found, in prose. Up to 24 KB."},
              "needs_two_checks": {"type": "boolean", "description": "The work touches root, logins or the owner's data. Can't be undone by a bot."},
              "deploy_script": _SCRIPT, "push_script": _SCRIPT, "restart_steps": _SCRIPT,
              "base_commits": {"type": "object", "additionalProperties": {"type": "string"},
                               "description": "{repo: commit} the work was built on, so the page can tell when live moved on."},
              "memory_draft": {"type": "object", "additionalProperties": False, "required": ["name", "summary"], "properties": {
                  "name": {"type": "string"}, "title": {"type": "string"}, "summary": {"type": "string"}, "history": {"type": "string"}},
                  "description": "The project's memory: what it is, how it works, why, where it lives. Saved when the post is marked done."},
              "archive_chats": {"type": "boolean", "description": "Archive the job's chats when the post is marked done (default true)."},
          }, ("remark",)),
    _tool("ask_job_owner", "Ask the owner about a job",
          "Ask the hub's owner something only they can answer about your running step. Posts the question on the job's board post "
          "and pauses the step. The answer comes as a chat message. Ask other bots in the project chat instead.",
          _ask, {"question": {"type": "string", "maxLength": 1200}}, ("question",)),
    _tool("get_board_job", "Read a board job",
          "The steps of a board post that runs as a job: who has each, its state and result, and whether its deploy script is out of date.",
          _get, {}, read_only=True),
    _tool("update_job_steps", "Change a job's steps",
          "Cloud assistants only: set which steps a job has and who does them, for steps that haven't started. The list replaces the "
          "waiting steps, so include every step. Give an open project's post its first steps to make it a job. "
          "Only the owner can approve a plan, or drop the second check or the wait for their OK.",
          _update, {"steps": STEPS_SCHEMA, "wait_for_ok": WAIT_SCHEMA, "two_checks": TWO_SCHEMA}),
]
