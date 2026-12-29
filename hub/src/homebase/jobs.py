"""Board posts that run as a job: brainstorm, plan, build, check, one step at a time.

The owner's ranking (roles.py) fills the steps. Homebase wakes the next bot, and holds the job where the owner is needed. Every change of a job goes
through this module, whoever asks (the board page, an MCP tool, a bot's runner tick), in one transaction. What must
happen outside it (webhook hints for new posts and chat messages) is collected in Effects and sent after the commit.

- job_projects / job_steps hold the job, over an ordinary board thread, project and chat (board.py, talk.py).
- Bots are named by their MCP profile here. bot_handoffs.py names them by handle.
- Whether a bot can take a step (live, held, usage left) is read before the transaction, in inventory(): the
  database has one lock, so nothing here may open it again while a transaction is open.
- Nothing here runs a command. Deploy, push and restart texts are stored for the owner to read and copy.
"""
from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass, field
from datetime import timedelta

from homebase import board as board_mod
from homebase import roles, talk
from homebase.auth import iso, now
from homebase.bot_runner import ATTACHED, normalize_agy_model
from homebase.talk import require

SEQ = {("brainstorm", 0): 1, ("plan", 0): 2, ("build", 0): 3, ("check", 1): 4, ("check", 2): 5}
KINDS = ("brainstorm", "plan", "build", "check")
RUNNING = ("working", "switching", "waiting_jak")  # a step in one of these belongs to its bot
AUTHOR = "hub-jobs"  # who the chat messages that hand a step over are from
CLOUD = ("claude-ai", "grokbot")  # they run at their makers: their usage and models can't be read or set here
CLOSERS = CLOUD  # the only bots that may mark a job post Done, once the owner confirmed
COMPANY = {"claude": "anthropic", "codex": "openai", "antigravity": "google", "grok": "xai",
           "claude-ai": "anthropic", "grokbot": "xai"}
MODEL_NOTE = {"claude-ai": "Model set in Claude", "grokbot": "Model set in Grok cloud"}
MAX_REMARK, MAX_ARTIFACT, MAX_SCRIPT = 1200, 400, 16 * 1024
MAX_FAILS = 2
MAX_TRIES = 20  # runner ticks, about 5 minutes
HANDOVER_WAIT = timedelta(minutes=10)
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_SHA = re.compile(r"[0-9a-f]{7,40}")
REASONS = {
    "waiting_for_ok": "Waiting for your OK on the plan",
    "role_empty": "No bot has this role yet. Choose a bot here, or rank some on the Bots page",
    "no_other_bot": "Every bot with this role is on the other side of the check. Choose a bot",
    "waiting_for_role": "Every bot with this role is busy or out of usage. Waiting for the first one back",
    "bot_held": "The bot is on hold",
    "bot_full": "The bot is out of usage",
    "bot_busy": "The bot is on another job",
    "bot_offline": "The bot isn't running",
    "bot_gone": "The bot's app isn't connected. Connect it again, or choose another bot",
    "bot_blocked": "Its terminal waits for you",
    "terminal_open": "waiting for its terminal to be closed, then changing the model",
    "switching_model": "Compacting, then changing the model",
    "handing_over": "Saving the last bot's work",
    "claim_in_way": "The bot has the same branch claimed for other work. It takes over when that claim is gone, or choose another bot",
    "question": "Waiting on your answer",
}
# Another account's board has no ranking and no Bots page: its owner chooses the bot on the job's card.
UNRANKED = "No bot is chosen for this step. Choose one here"


@dataclass
class Bot:
    profile: str
    handle: str
    adapter: str
    local: bool
    pool: str = ""
    live: bool = False
    seen: bool = False  # its runner has reported at least once
    held: bool = False
    gone: bool = False  # its app can't sign in: signed out, or never connected
    blocked: str = ""
    unread: bool = False
    full: bool = False  # a fresh reading says so; when nothing can be read it counts as having usage left
    model: str = ""
    effort: str = ""
    pct_5h: float | None = None
    pct_weekly: float | None = None

    @property
    def company(self) -> str:
        return COMPANY.get(self.profile) or COMPANY.get(self.handle) or COMPANY.get(self.adapter) or self.adapter

    @property
    def model_note(self) -> str:
        if self.local:
            return ""
        return MODEL_NOTE.get(self.profile) or MODEL_NOTE.get(self.handle) or "Cloud bot (model set there)"

    @property
    def can_take(self) -> bool:
        """It is there and has usage left. A cloud bot is taken to be, since nothing here can tell."""
        return not self.held and not self.gone and (not self.local or (self.live and not self.blocked and not self.full))


@dataclass
class Effects:
    """What to send once the transaction is committed."""
    posts: list[int] = field(default_factory=list)
    chats: list[int] = field(default_factory=list)


def _steps(conn, pid):
    return conn.execute("SELECT * FROM job_steps WHERE project_id=? ORDER BY seq", (pid,)).fetchall()


def _set(conn, table, key, value, **cols):
    cols["updated_at"] = iso(now())
    conn.execute(f"UPDATE {table} SET {', '.join(f'{c}=?' for c in cols)} WHERE {key}=?", (*cols.values(), value))


def _set_job(conn, pid, **cols):
    _set(conn, "job_projects", "project_id", pid, **cols)


def _set_step(conn, sid, **cols):
    _set(conn, "job_steps", "id", sid, **cols)


def job_row(conn, *, project=None, thread=None):
    require(project is not None or thread is not None, "Give the job's project or its board thread.")
    row = conn.execute("""SELECT j.*, p.name, p.lead, p.memory, p.finished FROM job_projects j
        JOIN talk_projects p ON p.id=j.project_id WHERE (? IS NULL OR j.project_id=?) AND (? IS NULL OR j.thread_id=?)""",
                       (project, project, thread, thread)).fetchone()
    require(row, "That post doesn't run as a job.")
    return row


def is_job(conn, thread) -> bool:
    return conn.execute("SELECT 1 FROM job_projects WHERE thread_id=?", (thread,)).fetchone() is not None


def step_name(step, steps=()) -> str:
    two = sum(s["kind"] == "check" for s in steps) > 1
    return step["kind"].capitalize() + (f" {step['check_index']}" if two and step["kind"] == "check" else "")


def _had(step) -> set[str]:
    """Every bot that has had this step."""
    return {b for b in (step["bot"], *step["past_bots"].split(",")) if b}


def _work_step(steps):
    """The step whose result is checked: build, or the last one before it."""
    return next((s for s in reversed(steps) if s["kind"] != "check"), None)


def excluded_for(step, steps) -> set[str]:
    """Bots that may not do STEP: nobody checks their own work, and two checks are two bots. A bot the owner chose for
    a check that hasn't started counts too; one from the ranking gives way, except to the check after it."""
    work = _work_step(steps)
    if step["kind"] != "check":
        mine = work is not None and work["seq"] == step["seq"]
        return {s["bot"] for s in steps if mine and s["kind"] == "check" and s["bot"] and not s["bot_auto"] and s["status"] != "done"}
    out = _had(work) if work else set()
    for other in steps:
        if other["kind"] == "check" and other["seq"] != step["seq"] and (
                other["status"] != "waiting" or not other["bot_auto"] or (step["bot_auto"] and other["seq"] < step["seq"])):
            out |= _had(other)
    return out


def _busy_with(conn, bot, pid):
    """Another job whose step this bot is on, also while the owner has its question: it goes on when that is answered."""
    row = conn.execute("""SELECT s.project_id FROM job_steps s JOIN job_projects j ON j.project_id=s.project_id
        WHERE s.bot=? AND s.project_id!=? AND s.status IN ('working','switching','waiting_jak') AND j.state!='done' LIMIT 1""",
                       (bot, pid)).fetchone()
    return row[0] if row else None


def ranked_for(conn, step, quick, inv) -> list[str]:
    """The bots with STEP's role, in the owner's order."""
    return [b for b in roles.ranking(conn)[roles.role_for(step["kind"], quick)] if b in inv]


def pick_bot(conn, pid, step, steps, inv, quick, *, exclude=frozenset()):
    """(profile, '') for the highest ranked bot that can take STEP now, or ('', why not). A check goes to another
    company than the work's if one of its bots can take it."""
    ranked = ranked_for(conn, step, quick, inv)
    if not ranked:
        return "", "role_empty"
    may = [b for b in ranked if b not in excluded_for(step, steps) | set(exclude)]
    if not may:
        return "", "no_other_bot"
    if all(inv[b].gone for b in may):
        return "", "bot_gone"
    free = [b for b in may if inv[b].can_take and _busy_with(conn, b, pid) is None]
    if not free:
        return "", "waiting_for_role"
    return _other_company_first(step, steps, inv, free)[0], ""


def _other_company_first(step, steps, inv, bots) -> list[str]:
    work = _work_step(steps)
    did = {inv[b].company for b in _had(work) if b in inv} if work and step["kind"] == "check" else set()
    return sorted(bots, key=lambda b: inv[b].company in did)  # stable: within each half the ranking stays


def recommend(conn, pid, steps, inv, quick) -> dict[int, str]:
    """Fill the steps (dicts) nobody was chosen for, in place, from the ranking. Returns {seq: why a step stays empty}.
    A step that already got a bot this way keeps it, unless that bot may not do it any more."""
    why = {}
    for step in steps:
        if step["status"] == "waiting" and step["bot_auto"] and (not step["bot"] or step["bot"] in excluded_for(step, steps)):
            bot, reason = pick_bot(conn, pid, step, steps, inv, quick)
            if bot != step["bot"]:
                step.update(bot=bot, model="", effort="")
            if reason:
                why[step["seq"]] = reason
    return why


def _cannot_start(conn, pid, bot: Bot | None) -> str:
    """Why the bot chosen for a step can't start it now, or ''."""
    if bot is None:
        return ""
    if bot.held:
        return "bot_held"
    if bot.gone:
        return "bot_gone"
    if bot.local and bot.seen and not bot.live:
        return "bot_offline"
    if bot.full:
        return "bot_full"
    return "bot_busy" if _busy_with(conn, bot.profile, pid) is not None else ""


# ------------------------------------------------------------------ telling bots

def _tell(conn, job, bot, text, fx: Effects):
    """A message to BOT in the job's chat, from Homebase."""
    chat = job["chat_id"]
    conn.execute("UPDATE talk_chats SET archived=NULL, closing=NULL WHERE id=?", (chat,))
    mid = conn.execute("INSERT INTO talk_messages(chat,author,body,created,from_owner) VALUES(?,?,?,?,0)",
                       (chat, AUTHOR, text[:2000], iso(now()))).lastrowid
    conn.execute("INSERT INTO talk_delivery VALUES(?,?)", (bot, mid))
    fx.chats.append(mid)


def _untell(conn, job, bot):
    """Drop Homebase's messages in this chat that BOT hasn't picked up: they are about a step it no longer has."""
    talk.clear_delivery(conn, "d.recipient=? AND d.message IN (SELECT id FROM talk_messages WHERE chat=? AND author=?)",
                        (bot, job["chat_id"], AUTHOR))


def _handles(conn):
    return dict(conn.execute("SELECT profile, handle FROM bot_profiles"))


def _last_step(step, steps) -> bool:
    return all(s["status"] == "done" for s in steps if s["id"] != step["id"])


def brief(conn, job, step, steps) -> str:
    """What the bot that gets STEP is told. All of it comes from the database, so it can be sent again."""
    pid, thread = job["project_id"], job["thread_id"]
    lines = [f"Job #{thread} ({job['name']}): the {step_name(step, steps)} step is yours. Read the post with get_post({thread})."]
    before = [s for s in steps if s["status"] == "done" and s["artifact_path"] and s["seq"] < step["seq"]]
    lines += [f"{step_name(s, steps)} result: {s['artifact_path']}" for s in before]
    if step["note"]:
        lines.append(step["note"])
    if step["handoff_id"]:
        lines.append(f"The last bot's saved work: get_work_handoff(id={step['handoff_id']}).")
    if step["kind"] == "check":
        lines.append("Check the work yourself. If something is wrong, finish with status=fail and all findings at once.")
    if _last_step(step, steps):
        lines.append("This is the last step: give finish_step the deploy_script, push_script and restart_steps if there "
                     "is something to put live, base_commits, and a memory_draft.")
    lines.append(f"When done, call finish_step(project={pid}) with a short remark and the path of the result. "
                 f"Ask @{board_mod.owner()} only through ask_job_owner. Don't mark the post done.")
    return "\n".join(lines)


# ------------------------------------------------------------------ what a bot's terminal must do

def queue_op(conn, bot: Bot | None, op, *, project=None, step=None, model="", effort="", handle="", profile=""):
    stamp = iso(now())
    handle, profile = handle or bot.handle, profile or bot.profile
    if op == "compact":
        same = conn.execute("SELECT id FROM bot_pending_ops WHERE bot_handle=? AND status IN ('pending','compacting')",
                            (handle,)).fetchone()
        if same:
            return same[0]
    return conn.execute("""INSERT INTO bot_pending_ops(bot_handle,profile,op,project_id,step_id,target_model,target_effort,
        created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                        (handle, profile, op, project, step, model, effort, stamp, stamp)).lastrowid


def _drop_ops(conn, step_id):
    conn.execute("""UPDATE bot_pending_ops SET status='cancelled', updated_at=? WHERE step_id=?
        AND status IN ('pending','compacting','switching')""", (iso(now()), step_id))


# ------------------------------------------------------------------ moving a job on

def _seat(conn, job, bot):
    """The bot on the step is in the project and its chat, and leads the project."""
    pid = job["project_id"]
    conn.execute("INSERT OR IGNORE INTO talk_members VALUES(?,?)", (pid, bot))
    conn.execute("INSERT OR IGNORE INTO talk_people VALUES(?,?)", (job["chat_id"], bot))
    conn.execute("UPDATE talk_projects SET lead=? WHERE id=?", (bot, pid))
    conn.execute("UPDATE talk_chats SET lead=? WHERE id=? AND lead=''", (bot, job["chat_id"]))


def _needs_switch(bot: Bot, model, effort) -> bool:
    if bot.adapter == "antigravity" and model:  # its CLI has one name for a model with its effort
        if bot.model == normalize_agy_model(model, effort or bot.effort):
            return bool(effort and effort != bot.effort)
    return bool((model and model != bot.model) or (effort and effort != bot.effort))


def _begin(conn, job, step, inv, fx, *, quiet=False):
    """Start STEP with its bot: change the model first if it must, else tell the bot. QUIET: the bot asked itself."""
    pid, bot = job["project_id"], step["bot"]
    _seat(conn, job, bot)
    _drop_ops(conn, step["id"])
    info = inv.get(bot)
    stamp = step["started_at"] or iso(now())
    _set_job(conn, pid, state="running", waiting_reason="", waiting_post_id=None)
    if info and info.local and _needs_switch(info, step["model"], step["effort"]):
        queue_op(conn, info, "compact_and_switch", project=pid, step=step["id"], model=step["model"], effort=step["effort"])
        _set_step(conn, step["id"], status="switching", wait_reason="switching_model")
        return False
    _set_step(conn, step["id"], status="working", wait_reason="", started_at=stamp)
    if not quiet:
        _tell(conn, job, bot, brief(conn, job, step, _steps(conn, pid)), fx)
    return True


def advance(conn, pid, inv, fx, *, just_did=""):
    """Start the next step if nothing holds the job. JUST_DID: the bot that just finished a step and is still at it.
    Returns the step the job is on, or None when every step is done."""
    job = job_row(conn, project=pid)
    conn.execute("UPDATE job_steps SET wait_reason='' WHERE project_id=? AND status='waiting' AND wait_reason!=''", (pid,))
    steps = _steps(conn, pid)
    if job["state"] != "done":
        filled = [dict(s) for s in steps]
        recommend(conn, pid, filled, inv, job["quick"])
        for old, new in zip(steps, filled):
            if old["bot"] != new["bot"]:
                _set_step(conn, old["id"], bot=new["bot"], model=new["model"], effort=new["effort"])
        steps = _steps(conn, pid)
    if job["state"] in ("done", "escalated", "waiting_jak"):
        return next((s for s in steps if s["status"] != "done"), None)
    step = next((s for s in steps if s["status"] != "done"), None)
    if step is None:
        script = conn.execute("SELECT 1 FROM job_release_scripts WHERE project_id=? AND superseded=0", (pid,)).fetchone()
        _set_job(conn, pid, state="ready_to_deploy" if script else "waiting_done", waiting_reason="")
        return None
    if step["status"] in RUNNING:
        return step
    planned = any(s["kind"] == "plan" and s["status"] == "done" for s in steps)
    if job["wait_for_ok"] and not job["ok_at"] and planned:
        _set_job(conn, pid, state="waiting_ok")
        _set_step(conn, step["id"], wait_reason="waiting_for_ok")
        return _steps(conn, pid)[steps.index(step)]
    bot = step["bot"]
    if bot in excluded_for(step, steps):
        bot = ""  # it ended up doing the work itself (a handoff), so another bot checks
    reason, auto = "", step["bot_auto"]
    if bot and not auto:
        reason = _cannot_start(conn, pid, inv.get(bot))
    elif bot:
        if bot not in inv or not inv[bot].can_take or _busy_with(conn, bot, pid) is not None:
            bot = ""  # it came from the ranking, so the next one there may do it
    if not bot:
        bot, reason = pick_bot(conn, pid, step, steps, inv, job["quick"])
        auto = 1
        if bot != step["bot"]:
            _set_step(conn, step["id"], model="", effort="")  # model and effort are the bot's, not the step's
    if reason:
        _set_step(conn, step["id"], wait_reason=reason, **({"bot": "", "bot_auto": 1} if auto else {}))
        _set_job(conn, pid, state="waiting_bot")
    else:
        _set_step(conn, step["id"], bot=bot, bot_auto=auto)
        step = conn.execute("SELECT * FROM job_steps WHERE id=?", (step["id"],)).fetchone()
        _begin(conn, job, step, inv, fx, quiet=bot == just_did)
    return conn.execute("SELECT * FROM job_steps WHERE id=?", (step["id"],)).fetchone()


def _reopen(conn, step, note=""):
    _set_step(conn, step["id"], status="waiting", wait_reason="", finished_at=None, started_at=None, note=note, handoff_id=None)


def step_moved(conn, pid, old, new, handoff_id=None):
    """A usage handoff gave OLD's work in this project to NEW (bot_handoffs._move_claims): its step goes along."""
    fx = Effects()
    for step in conn.execute("""SELECT s.* FROM job_steps s JOIN job_projects j ON j.project_id=s.project_id
            WHERE s.project_id=? AND s.bot=? AND j.state!='done' AND s.status IN ('working','switching','waiting_jak')""",
                             (pid, old)).fetchall():
        job = job_row(conn, project=pid)
        _drop_ops(conn, step["id"])
        _untell(conn, job, old)
        _set_step(conn, step["id"], bot=new, bot_auto=1, past_bots=",".join(sorted(_had(step) - {new})),
                  handoff_id=handoff_id, status="waiting_jak" if step["status"] == "waiting_jak" else "working",
                  wait_reason=step["wait_reason"] if step["status"] == "waiting_jak" else "",
                  started_at=step["started_at"] or iso(now()), model="", effort="")  # the new bot goes on with its own model
        _seat(conn, job, new)
        if step["status"] != "waiting_jak":
            moved = conn.execute("SELECT * FROM job_steps WHERE id=?", (step["id"],)).fetchone()
            _tell(conn, job, new, brief(conn, job, moved, _steps(conn, pid)), fx)


def owner_replied(conn, thread, body, fx) -> None:
    """The owner answered on the board: the bot that asked gets it in the job's chat and goes on."""
    row = conn.execute("SELECT project_id FROM job_projects WHERE thread_id=? AND state='waiting_jak'", (thread,)).fetchone()
    if row is None:
        return
    job = job_row(conn, project=row[0])
    step = next((s for s in _steps(conn, row[0]) if s["status"] == "waiting_jak"), None)
    _set_job(conn, row[0], state="running", waiting_reason="", waiting_post_id=None)
    if step is None:
        return
    _set_step(conn, step["id"], status="working", wait_reason="")
    mid = conn.execute("INSERT INTO talk_messages(chat,author,body,created,from_owner) VALUES(?,?,?,?,1)",
                       (job["chat_id"], board_mod.owner(), body, iso(now()))).lastrowid
    conn.execute("INSERT INTO talk_delivery VALUES(?,?)", (step["bot"], mid))
    conn.execute("INSERT OR IGNORE INTO talk_owner_targets VALUES(?,?)", (mid, step["bot"]))
    fx.chats.append(mid)


def handoff_excludes(conn, work_id) -> set[str]:
    """Profiles a usage handoff of this claim must not go to: whoever may not do the job step it belongs to."""
    row = conn.execute("""SELECT s.* FROM talk_work w JOIN active_work a ON a.id=w.work
        JOIN job_steps s ON s.project_id=w.project AND s.bot=a.bot
        WHERE w.work=? AND s.status IN ('working','switching','waiting_jak')""", (work_id,)).fetchone()
    return excluded_for(row, _steps(conn, row["project_id"])) if row else set()


def handoff_order(conn, work_id) -> list[str] | None:
    """For a claim of a job: the bots a usage handoff may give it to, best first, by the ranking of the step's role.
    None when the claim isn't a running step's, or nobody has the role: then any bot may take it."""
    row = conn.execute("""SELECT s.*, j.quick FROM talk_work w JOIN job_projects j ON j.project_id=w.project
        JOIN job_steps s ON s.project_id=w.project WHERE w.work=? AND j.state!='done'
        AND s.status IN ('working','switching','waiting_jak')""", (work_id,)).fetchone()
    if row is None:
        return None
    inv = {r["profile"]: Bot(r["profile"], r["handle"], r["adapter"], True) for r in conn.execute("SELECT profile, handle, adapter FROM bot_profiles")}
    ranked = ranked_for(conn, row, row["quick"], inv)
    if not ranked:
        return None
    pid, steps = row["project_id"], _steps(conn, row["project_id"])
    return _other_company_first(row, steps, inv, [b for b in ranked if _busy_with(conn, b, pid) is None])


def step_holder(conn, work_id) -> str:
    """The bot on the running step of the job this claim belongs to, or ''."""
    row = conn.execute("""SELECT s.bot FROM talk_work w JOIN job_steps s ON s.project_id=w.project
        JOIN job_projects j ON j.project_id=w.project WHERE w.work=? AND j.state!='done'
        AND s.status IN ('working','switching','waiting_jak')""", (work_id,)).fetchone()
    return row[0] if row else ""


def on_other_jobs(conn, work_id) -> set[str]:
    """If this claim carries a running step along: the bots that are on another job, so they can't get it."""
    row = conn.execute("""SELECT s.project_id FROM active_work a JOIN talk_work w ON w.work=a.id
        JOIN job_steps s ON s.project_id=w.project AND s.bot=a.bot JOIN job_projects j ON j.project_id=s.project_id
        WHERE a.id=? AND j.state!='done' AND s.status IN ('working','switching','waiting_jak')""", (work_id,)).fetchone()
    return {r[0] for r in conn.execute("SELECT DISTINCT bot FROM job_steps WHERE bot!=''")
            if _busy_with(conn, r[0], row[0]) is not None} if row else set()


def _open_handover(conn, step_id):
    """The pending order to save the files of the bot this step is taken from."""
    return conn.execute("SELECT * FROM bot_pending_ops WHERE step_id=? AND op='hand_over' AND status='pending'", (step_id,)).fetchone()


def changing_hands(conn, work_id) -> bool:
    """The owner gave the step of this claim to another bot, and the files are still being saved."""
    return conn.execute("""SELECT 1 FROM active_work a JOIN talk_work w ON w.work=a.id JOIN bot_pending_ops o
        ON o.project_id=w.project AND o.profile=a.bot WHERE a.id=? AND o.op='hand_over' AND o.status='pending'""",
                        (work_id,)).fetchone() is not None


def link_handoff(conn, work_id, handoff_id, *, waiting) -> None:
    """Note on a usage handoff which job step it carries. While it has no receiver the step says so (views)."""
    row = conn.execute("""SELECT s.*, a.bot AS had FROM talk_work w JOIN active_work a ON a.id=w.work
        JOIN job_steps s ON s.project_id=w.project WHERE w.work=? AND s.status IN
        ('working','switching','waiting_jak')""", (work_id,)).fetchone()
    if row and row["had"] in _had(row):
        conn.execute("UPDATE bot_handoffs SET job_project_id=?, job_step_id=? WHERE id=?", (row["project_id"], row["id"], handoff_id))
        if waiting:
            conn.execute("UPDATE job_steps SET handoff_id=? WHERE id=?", (handoff_id, row["id"]))


# ------------------------------------------------------------------ checking what is handed in

def _clean(name, value, limit, *, one_line=False):
    from homebase.bot_usage import check_text_and_plugins

    if value in (None, ""):
        return ""
    require(isinstance(value, str), f"{name} must be text.")
    value = value.strip()
    require(len(value.encode()) <= limit, f"{name} is limited to {limit:,} bytes.")
    require(not one_line or len(value.splitlines()) <= 1, f"{name} must be one line.")
    problem = check_text_and_plugins(name, value)
    require(not problem, f"Refused: {problem}.")
    return value


def _remark(value, name="remark"):
    from homebase.bot_usage import check_text_and_plugins

    board_mod._post_text("", value)
    board_mod.check_agent_limits(value, label=f"A {name}", limit=MAX_REMARK)
    problem = check_text_and_plugins(name, value)
    require(not problem, f"Refused: {problem}.")
    return value.strip()


def parse_steps(raw, *, two_checks=False, wait_for_ok=False) -> list[dict]:
    """The steps someone asked for, in working order and without repeats."""
    require(isinstance(raw, list) and raw, "Choose at least one step: brainstorm, plan, build or check.")
    out, checks = [], 0
    for item in raw:
        require(isinstance(item, dict) and not set(item) - {"kind", "step", "bot", "model", "effort", "recommended"},
                "Each step is {step, bot, model, effort}.")
        kind = item.get("kind") or item.get("step")
        require(kind in KINDS, "A step is brainstorm, plan, build or check.")
        values = {k: item.get(k) or "" for k in ("bot", "model", "effort")}
        require(all(isinstance(v, str) for v in values.values()), "bot, model and effort are text.")
        auto = item.get("recommended", False)  # the page's bot from the ranking, not one the owner chose
        require(isinstance(auto, bool), "recommended is true or false.")
        checks += kind == "check"
        index = checks if kind == "check" else 0
        require(checks <= 2, "A job has at most two checks.")
        require((kind, index) not in {(s["kind"], s["check_index"]) for s in out}, f"{kind} is listed twice.")
        out.append({"kind": kind, "check_index": index, "bot_auto": int(auto or not values["bot"].strip()), **{k: v.strip().lstrip("@") if k == "bot" else v.strip()
                                                           for k, v in values.items()}})
    while two_checks and checks < 2:
        checks += 1
        out.append({"kind": "check", "check_index": checks, "bot": "", "bot_auto": 1, "model": "", "effort": ""})
    require(not wait_for_ok or any(s["kind"] == "plan" for s in out), "Waiting for an OK needs a plan step.")
    return sorted(out, key=lambda s: SEQ[s["kind"], s["check_index"]])


def _check_distinct(steps):
    """Refuse a bot chosen to check its own work, or for both checks."""
    checks = [s["bot"] for s in steps if s["kind"] == "check" and s["bot"] and not s["bot_auto"]]
    work = _work_step(steps)
    require(not (work and work["bot"] and not work["bot_auto"] and work["bot"] in checks), "Another bot has to do the check.")
    require(len(checks) == len(set(checks)), "The two checks need two different bots.")


class Jobs:
    """Jobs in one board. CFG only for the hub owner's own (home) board: another account's has no local bots."""

    def __init__(self, board: board_mod.BoardStore, cfg=None, *, holds=None):
        from homebase.bot_handoffs import BotHandoffStore, HandoffConfig

        self.board, self.db, self.cfg = board, board.db, cfg
        self.home = board_mod.acting_owner() is None
        self.work_root = getattr(cfg, "work_root", None) if self.home else None
        self.holds = holds or BotHandoffStore(board.db, HandoffConfig.load_safe(
            getattr(cfg, "handoff_config_file", None) if self.home else None), work_root=self.work_root)

    # -------------------------------------------------------------- bots

    def inventory(self) -> dict[str, Bot]:
        """Every bot a step can have, by profile. Opens the database: never call it inside a transaction."""
        store, at = self.holds, now()
        # Set by Spaces on each account's board; a runner on this machine is judged by whether it is live instead.
        connected = getattr(self.board, "connected", None)
        connected = connected() if connected else None
        with self.db.connect() as conn:
            rows = [tuple(r) for r in conn.execute("SELECT profile, handle, adapter FROM bot_profiles")]
            have = {r[0] for r in rows} | {r[1] for r in rows}
            for r in conn.execute("SELECT name FROM mcp_agents WHERE name IN (?,?)", CLOUD):
                if r[0] not in have:
                    rows.append((r[0], r[0], "remote"))
            states = {r["bot_handle"]: r for r in conn.execute("SELECT * FROM bot_runner_state")}
            pools = {r["pool"]: r for r in conn.execute("SELECT * FROM bot_usage_pools")}
            resting = {r[0] for r in conn.execute(
                "SELECT DISTINCT pool FROM bot_handoffs WHERE wake_held=1 AND is_drill=0 AND status IN ('offered','waiting','accepted')")}
            # A bot made on the Bots page starts with the model saved there; an older one's loop reports its own.
            saved = {}
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='bot_enrollments'").fetchone():
                saved = {r[0]: json.loads(r[1]) for r in conn.execute("SELECT profile, spec FROM bot_enrollments WHERE state='ready'")}
            paused = set()
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='channel_pauses'").fetchone():
                paused = {r[0] for r in conn.execute("SELECT target FROM channel_pauses")}
        seen_at = {h: r["updated_at"] for h, r in states.items()}
        out = {}
        for profile, handle, adapter in rows:
            canon = store.canonical_bot(profile)
            local = self.home and adapter != "remote" and profile not in CLOUD and handle not in CLOUD
            bot = Bot(profile, handle, adapter, local)
            bot.held = bool({profile, handle, canon} & paused)
            bot.gone = not local and connected is not None and not {profile, handle, canon} & connected
            if local:
                state = states.get(canon)
                bot.seen, bot.live = state is not None, store._runner_live(canon, seen_at, at)
                bot.held = bot.held or store.is_held(profile)
                if state is not None:
                    # An open terminal holds back a handoff's wake, but not a chat message, which is how a step starts.
                    bot.blocked = "" if state["delivery_blocked"] == ATTACHED else state["delivery_blocked"]
                    bot.model, bot.effort = state["current_model"], state["current_effort"]
                if profile in saved:
                    bot.model, bot.effort = saved[profile].get("model", ""), saved[profile].get("effort", "")
                bot.pool = store.pool_for(canon)
                bot.unread = True
                row = pools.get(bot.pool)
                if row is not None:
                    bot.pct_5h, bot.pct_weekly = row["pct_5h"], row["pct_weekly"]
                    fresh = row["status"] == "ok" and not store._pool_stale(row["updated_at"], at)
                    bot.unread = not fresh
                    bot.full = bot.pool in resting or (fresh and not store.has_headroom(canon, now_dt=at))
            out[profile] = bot
        return out

    def catalog(self, bot: Bot) -> dict:
        """The models and efforts this bot's CLI offers, as last read ({} when nobody has read them)."""
        from homebase import bots

        if not bot.local:
            return {}
        reported = bots.runner_model_list(self.db, bot.profile)
        return reported or bots.live_catalog(db=self.db, allow_live=False).get(bot.adapter) or {}

    def choices(self, locked=None) -> list[dict]:
        """The bots the page offers for a step, with what their CLI can run. LOCKED: {handle: why its model is fixed}."""
        from homebase import bot_model_lists

        inv = self.inventory()
        with self.db.connect() as conn:
            busy = {p for p in inv if _busy_with(conn, p, 0) is not None}
        out = []
        for bot in sorted(inv.values(), key=lambda b: (not b.local, b.handle)):
            listed = bot_model_lists.with_short_models(self.catalog(bot), bot.model) if bot.local else {}
            fixed = (locked or {}).get(bot.handle, "")
            state = "not connected" if bot.gone else "" if not bot.local else "held" if bot.held else "offline" if not bot.live else "full" if bot.full \
                else "needs you" if bot.blocked else "busy" if bot.profile in busy else "usage unknown" if bot.unread else ""
            out.append({"bot": bot.profile, "handle": bot.handle, "local": bot.local, "state": state,
                        "pct_5h": bot.pct_5h, "pct_weekly": bot.pct_weekly, "model": bot.model, "effort": bot.effort,
                        "can_set_model": bot.local and not fixed, "model_note": bot.model_note or fixed,
                        **{k: listed.get(k) or ({} if k in ("model_labels", "efforts_by_model") else [])
                           for k in ("short_models", "more_models", "model_labels", "efforts", "efforts_by_model")}})
        return out

    def _resolve(self, steps, inv):
        """Turn the bots named in STEPS into profiles and check each model against that bot's own list."""
        from homebase import bot_lifecycle, bot_runner

        with self.db.connect() as conn:
            for step in steps:
                if step["bot"]:
                    step["bot"] = talk.profile(conn, step["bot"], self.board.mentions)
                    require(step["bot"] in inv, "That bot can't take a step.")
        for step in steps:
            bot = inv.get(step["bot"])
            if not (step["model"] or step["effort"]):
                continue
            require(bot, "Choose the bot before its model or effort.")
            require(bot.local, f"{bot.handle}: {bot.model_note.lower()}. Homebase can't change it.")
            bot_runner.validate_model(step["model"])
            bot_runner.validate_effort(step["effort"])
            listed = self.catalog(bot)
            require(listed.get("models") or not step["model"], f"{bot.handle}'s model list hasn't been read yet.")
            bot_lifecycle.check_catalog(bot.adapter, step["model"], step["effort"], {bot.adapter: listed},
                                        current_model=bot.model, current_effort=bot.effort)
        _check_distinct(steps)
        require(all(s["bot"] for s in steps) or self.home, "Choose a bot for each step.")
        return steps

    def announce(self, fx: Effects):
        for pid in fx.posts:
            self.board.announce(pid)
        for mid in fx.chats:
            talk._notify_parts(self.db, self.board, self.cfg if self.home else None, mid)

    # -------------------------------------------------------------- starting a job

    def prepare(self, steps, *, wait_for_ok=False, two_checks=False):
        """Check a new job's steps before anything is saved. Returns what attach() needs."""
        inv = self.inventory()
        return self._resolve(parse_steps(steps, two_checks=two_checks, wait_for_ok=wait_for_ok), inv), inv

    def recommended(self, steps, *, two_checks=False, quick=False) -> list[dict]:
        """What a new job with these steps would get from the ranking now, for the page to show before posting."""
        wanted, inv = parse_steps(steps, two_checks=two_checks), self.inventory()
        rows = [{**s, "seq": SEQ[s["kind"], s["check_index"]], "status": "waiting", "past_bots": ""} for s in wanted]
        with self.db.connect() as conn:
            why = recommend(conn, 0, rows, inv, quick)
        return [{"step": s["kind"], "bot": s["bot"], "recommended": bool(s["bot_auto"]),
                 "why": self._reason(why.get(s["seq"], ""))} for s in rows]

    def _reason(self, code):
        """What a waiting reason says on this board."""
        return UNRANKED if code == "role_empty" and not self.home else REASONS.get(code, code)

    def attach(self, conn, pid, steps, inv, fx, *, wait_for_ok=False, quick=False):
        """Make project PID a job and start its first step, in the caller's transaction."""
        project = conn.execute("SELECT * FROM talk_projects WHERE id=?", (pid,)).fetchone()
        require(project and pid > 1 and project["finished"] is None, "Choose an open project.")
        stamp = iso(now())
        chat = conn.execute("SELECT id FROM talk_chats WHERE project=? AND archived IS NULL ORDER BY id LIMIT 1", (pid,)).fetchone()
        chat = chat[0] if chat else conn.execute("INSERT INTO talk_chats(project,title,lead) VALUES(?,?,?)",
                                                 (pid, project["name"], project["lead"])).lastrowid
        conn.execute("INSERT OR IGNORE INTO talk_people SELECT ?,bot FROM talk_members WHERE project=?", (chat, pid))
        two = sum(s["kind"] == "check" for s in steps) == 2
        conn.execute("""INSERT INTO job_projects(project_id,thread_id,chat_id,wait_for_ok,two_checks,quick,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?)""", (pid, project["thread"], chat, int(bool(wait_for_ok)), int(two), int(bool(quick)), stamp, stamp))
        for step in steps:
            self._insert(conn, pid, step)
        advance(conn, pid, inv, fx)

    @staticmethod
    def _insert(conn, pid, step):
        conn.execute("""INSERT INTO job_steps(project_id,seq,kind,check_index,bot,bot_auto,model,effort,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?)""", (pid, SEQ[step["kind"], step["check_index"]], step["kind"], step["check_index"],
                                           step["bot"], step["bot_auto"], step["model"], step["effort"], iso(now())))

    def start_on_thread(self, conn, thread, steps, inv, fx, *, wait_for_ok=False, quick=False):
        """The owner's new board post runs as a job: give it its project."""
        title = conn.execute("SELECT title FROM board_posts WHERE id=?", (thread,)).fetchone()[0]
        talk.standing(conn, board_mod.owner())  # keeps project 1 for Small changes
        pid = conn.execute("INSERT INTO talk_projects(name,lead,thread) VALUES(?,'',?)",
                           (talk.label(title[:120]), thread)).lastrowid
        self.attach(conn, pid, steps, inv, fx, wait_for_ok=wait_for_ok, quick=quick)
        return pid

    # -------------------------------------------------------------- a bot finishes a step

    def finish_step(self, who, *, project=None, thread=None, remark="", artifact_path="", status="done", findings="",
                    needs_two_checks=False, deploy_script="", push_script="", restart_steps="", base_commits=None,
                    memory_draft=None, archive_chats=True, may_write_memory=False) -> dict:
        remark = _remark(remark)
        artifact = _clean("artifact_path", artifact_path, MAX_ARTIFACT, one_line=True)
        findings = _clean("findings", findings, board_mod.MAX_DETAIL_BYTES)
        board_mod.check_detail(findings)
        scripts = [_clean(n, v, MAX_SCRIPT) for n, v in
                   (("deploy_script", deploy_script), ("push_script", push_script), ("restart_steps", restart_steps))]
        require(status in ("done", "fail"), "status is done or fail.")
        base = self._check_commits(base_commits)
        draft = self._check_draft(memory_draft)
        inv, fx = self.inventory(), Effects()
        with self.db.transaction() as conn:
            job = job_row(conn, project=project, thread=thread)
            pid = job["project_id"]
            steps = _steps(conn, pid)
            step = next((s for s in steps if s["bot"] == who and (s["status"] == "working" or (
                s["status"] == "switching" and s["started_at"] and s["wait_reason"] == "switching_model"))), None)
            require(step and job["state"] != "done", self._not_yours(conn, who, steps))
            require(status == "done" or step["kind"] == "check", "Only a check can fail.")
            require(not findings or status == "fail", "findings go with status=fail.")
            if needs_two_checks and not job["two_checks"]:
                self._add_second_check(conn, pid, steps)
                job, steps = job_row(conn, project=pid), _steps(conn, pid)
            last = _last_step(step, steps)
            extras = any(scripts) or base or draft
            require(not extras or (last and status == "done"),
                    "Only the last step hands over deploy, push and restart texts, base_commits and the memory draft.")
            _drop_ops(conn, step["id"])
            name = step_name(step, steps)
            if status == "fail":
                out = self._failed(conn, job, step, steps, who, remark, findings, artifact, inv, fx)
            else:
                _set_step(conn, step["id"], status="done", wait_reason="", finished_at=iso(now()), artifact_path=artifact, note="")
                if draft:
                    self._keep_draft(conn, pid, who, draft, may_write_memory)
                if last and archive_chats:
                    _set_job(conn, pid, archive_pending=1)
                    conn.execute("UPDATE talk_chats SET archive_pending=1 WHERE project=? AND archived IS NULL", (pid,))
                script = None
                if any(scripts):
                    conn.execute("UPDATE job_release_scripts SET superseded=1 WHERE project_id=?", (pid,))
                    script = conn.execute("""INSERT INTO job_release_scripts(project_id,post_id,author,deploy_script,push_script,
                        restart_steps,base_commits,created_at) VALUES(?,?,?,?,?,?,?,?)""",
                        (pid, job["thread_id"], who, *scripts, json.dumps(base or self._built_on(conn, pid)), iso(now()))).lastrowid
                nxt = advance(conn, pid, inv, fx, just_did=who)
                post = self.board.add_reply(conn, job["thread_id"], who, f"{name} finished",
                                            self._remark_text(conn, pid, f"**{name} finished.** {remark}", artifact, nxt))
                fx.posts.append(post)
                _set_step(conn, step["id"], remark_post_id=post)
                if script:
                    conn.execute("UPDATE job_release_scripts SET post_id=? WHERE id=?", (post, script))
                compacting = False
                if (nxt is None or nxt["bot"] != who) and who in inv and inv[who].local:
                    queue_op(conn, inv[who], "compact", project=pid)
                    compacting = True
                out = self._answer(conn, pid, nxt, who, post, compacting)
        self.announce(fx)
        self.tick()  # a bot just became free: another job may be waiting for it
        return out

    def _not_yours(self, conn, who, steps):
        mine = next((s for s in steps if s["bot"] == who and s["status"] in RUNNING), None)
        if mine and mine["status"] == "waiting_jak":
            return f"This step waits for @{board_mod.owner()}'s answer. You get a chat message when it is there."
        if any(who in s["past_bots"].split(",") and s["status"] in RUNNING for s in steps):
            return "This step was given to another bot. Stop work on it."
        return "You have no running step in this job."

    @staticmethod
    def _add_second_check(conn, pid, steps):
        have = {s["check_index"] for s in steps if s["kind"] == "check"}
        for index in {1, 2} - have:
            Jobs._insert(conn, pid, {"kind": "check", "check_index": index, "bot": "", "bot_auto": 1, "model": "", "effort": ""})
        _set_job(conn, pid, two_checks=1)

    def _failed(self, conn, job, step, steps, who, remark, findings, artifact, inv, fx):
        pid, name, rounds = job["project_id"], step_name(step, steps), job["check_fail_rounds"] + 1
        owner, work = board_mod.owner(), _work_step(steps)
        stop = rounds >= MAX_FAILS or work is None
        worker = _handles(conn).get(work["bot"], work["bot"]) if work else ""
        end = (f"Paused for @{owner}." if stop else f"Next: back to {step_name(work, steps)}{f' ({worker})' if worker else ''}.")
        post = self.board.add_reply(
            conn, job["thread_id"], who, f"{name} failed",
            f"**{name} failed (round {rounds} of {MAX_FAILS}).** {remark}{chr(10) * 2 + artifact if artifact else ''}\n\n{end}",
            tags=["check", "failed"], detail=findings or None)
        fx.posts.append(post)
        _set_step(conn, step["id"], remark_post_id=post, artifact_path=artifact)
        if stop:
            _set_step(conn, step["id"], status="failed", wait_reason="", finished_at=iso(now()))
            _set_job(conn, pid, state="escalated", check_fail_rounds=rounds, waiting_reason="The check failed", waiting_post_id=post)
            nxt = None
        else:
            _set_job(conn, pid, check_fail_rounds=rounds)
            self._send_back(conn, pid, work, steps, post, bool(findings))
            nxt = advance(conn, pid, inv, fx, just_did=who)
        return self._answer(conn, pid, nxt, who, post, False)

    @staticmethod
    def _send_back(conn, pid, work, steps, post, detail):
        """The work goes back to its bot, then every check runs again."""
        read = f"get_post({post})" + (f" and get_detail({post})" if detail else "")
        _reopen(conn, work, f"The check found problems: read {read}, fix all of them, then finish the step again.")
        for s in steps:
            if s["kind"] == "check":
                _reopen(conn, s, f"The findings in post #{post} were worked on. Check them again first.")

    def _remark_text(self, conn, pid, text, artifact, nxt):
        job, owner = job_row(conn, project=pid), board_mod.owner()
        if artifact:
            text += f"\n\nResult: {artifact}"
        if nxt is None:
            end = (f"@{owner} ready to put live: the commands are on this post." if job["state"] == "ready_to_deploy"
                   else f"@{owner} all steps are finished. Mark it Done when you're happy with it.")
        elif job["state"] == "waiting_ok":
            end = f"@{owner} waiting for your OK on the plan."
        else:
            who = _handles(conn).get(nxt["bot"], nxt["bot"])
            end = f"Next: {step_name(nxt, _steps(conn, pid))}" + (f" ({who})" if who else "") + "."
            if job["state"] == "waiting_bot":
                end += f" {self._reason(nxt['wait_reason'])}."
        return f"{text}\n\n{end}"

    def _answer(self, conn, pid, nxt, who, post, compacting):
        job, steps = job_row(conn, project=pid), _steps(conn, pid)
        mine = bool(nxt is not None and nxt["bot"] == who and nxt["status"] == "working")
        out = {"project": pid, "thread": job["thread_id"], "board_reply_id": post, "state": job["state"], "continued": mine,
               "next_step": step_name(nxt, steps) if nxt is not None else None,
               "next_bot": _handles(conn).get(nxt["bot"], nxt["bot"]) if nxt is not None else None, "compacting": compacting}
        if mine:
            out["do_now"] = brief(conn, job, nxt, steps)
        else:
            out["do_now"] = "Stop here. Homebase tells whoever is next" + (" and compacts your context." if compacting else ".")
        return out

    def _check_commits(self, value):
        if not value:
            return {}
        require(isinstance(value, dict) and len(value) <= 20 and all(
            isinstance(k, str) and _REPO.fullmatch(k) and isinstance(v, str) and _SHA.fullmatch(v) for k, v in value.items()),
            "base_commits is {repo: commit} with the commits the work was built on.")
        return value

    def _built_on(self, conn, pid):
        """The commits this project's claims started from; a deploy script is out of date once live has moved past them."""
        return {r["repo"]: r["base"] for r in conn.execute(
            "SELECT a.repo, a.base FROM active_work a JOIN talk_work w ON w.work=a.id WHERE w.project=?", (pid,))
            if _SHA.fullmatch(r["base"] or "")}

    def _check_draft(self, draft):
        from homebase import handoffs

        if not draft:
            return None
        require(isinstance(draft, dict) and not set(draft) - {"name", "title", "summary", "history"},
                "memory_draft is {name, title, summary, history}.")
        handoffs.check_name(draft.get("name"))
        _clean("memory summary", draft.get("summary"), handoffs.MAX_SUMMARY)
        _clean("memory history", draft.get("history"), handoffs.MAX_CALL)
        _clean("memory title", draft.get("title"), handoffs.MAX_TITLE, one_line=True)
        require(draft.get("summary"), "A memory draft needs a summary.")
        return {k: v for k, v in draft.items() if v}

    def _keep_draft(self, conn, pid, who, draft, may_write):
        from homebase import handoffs

        project = conn.execute("SELECT * FROM talk_projects WHERE id=?", (pid,)).fetchone()
        existing = handoffs.HandoffStore(None)._row(conn, draft["name"])
        require(talk._can_write_project_memory(conn, who, project, project, existing, draft["name"], has_memory_write=may_write),
                f"The memory {draft['name']} belongs to something else. Use a new name.")
        _set_job(conn, pid, memory_draft_name=draft["name"],
                 memory_draft_json=json.dumps({**draft, "drafted_by": who, "drafted_at": iso(now()), "update": existing is not None}))

    # -------------------------------------------------------------- the owner

    def ask_owner(self, who, question, *, project=None, thread=None) -> dict:
        question, fx, owner = _remark(question, "question"), Effects(), board_mod.owner()
        with self.db.transaction() as conn:
            job = job_row(conn, project=project, thread=thread)
            steps = _steps(conn, job["project_id"])
            step = next((s for s in steps if s["bot"] == who and s["status"] == "working"), None)
            require(step and job["state"] == "running", self._not_yours(conn, who, steps))
            text = question if f"@{owner}" in question else f"@{owner} {question}"
            post = self.board.add_reply(conn, job["thread_id"], who, f"Question about {step_name(step, steps)}", text, tags=["question"])
            _set_step(conn, step["id"], status="waiting_jak", wait_reason="question")
            _set_job(conn, job["project_id"], state="waiting_jak", waiting_post_id=post)
            fx.posts.append(post)
        self.announce(fx)
        return {"board_reply_id": post, "do_now": f"Stop here. You get a chat message when @{owner} has answered."}

    def _owner_change(self, thread, change):
        """Run CHANGE(conn, job, steps, inv, fx) as the owner, move the job on, and return its new view."""
        inv, fx = self.inventory(), Effects()
        with self.db.transaction() as conn:
            job = job_row(conn, thread=thread)
            require(job["state"] != "done", "This job is already done.")
            change(conn, job, _steps(conn, job["project_id"]), inv, fx)
            advance(conn, job["project_id"], inv, fx)
        self.announce(fx)
        self.tick()
        return self.views([thread]).get(thread)

    def approve_plan(self, thread, changes="") -> dict:
        def change(conn, job, steps, inv, fx):
            require(job["state"] == "waiting_ok", "No plan is waiting for your OK.")
            text = changes.strip() if isinstance(changes, str) else ""
            if not text:
                self._owner_note(conn, job, "Plan approved. Continuing.", fx)
                _set_job(conn, job["project_id"], state="running", ok_by=board_mod.owner(), ok_at=iso(now()))
                return
            post = self._owner_note(conn, job, text, fx)
            plan = next(s for s in steps if s["kind"] == "plan")
            _reopen(conn, plan, f"@{board_mod.owner()} wants changes to the plan: read get_post({post}).")
            _set_job(conn, job["project_id"], state="running")
        return self._owner_change(thread, change)

    def after_failed_checks(self, thread, action) -> dict:
        def change(conn, job, steps, inv, fx):
            require(job["state"] == "escalated", "No failed check is waiting for you.")
            require(action in ("retry_build", "continue"), "Choose retry_build or continue.")
            failed = next(s for s in steps if s["status"] == "failed")
            _set_job(conn, job["project_id"], state="running", check_fail_rounds=0, waiting_reason="", waiting_post_id=None)
            work = _work_step(steps)
            if action == "retry_build" and work is not None:
                self._owner_note(conn, job, f"Sent back to {step_name(work, steps)}.", fx)
                self._send_back(conn, job["project_id"], work, steps, failed["remark_post_id"], True)
            else:
                # The check's bot still has to finish it: only the last step hands over the scripts and the memory.
                self._owner_note(conn, job, "Accepted as it is. Continuing.", fx)
                _reopen(conn, failed, f"@{board_mod.owner()} accepts the work with the problems you found. Don't check "
                                      "them again: finish the step as done.")
        return self._owner_change(thread, change)

    def rebuild(self, thread, *, skip_check=False) -> dict:
        def change(conn, job, steps, inv, fx):
            script = self._script(conn, job["project_id"])
            require(script and job["state"] == "ready_to_deploy", "There is no deploy script to rebuild.")
            moved = self.moved(json.loads(script["base_commits"]))
            conn.execute("UPDATE job_release_scripts SET superseded=1 WHERE project_id=?", (job["project_id"],))
            what = ", ".join(f"{m['repo']} {m['built']} is now {m['live']}" for m in moved) or "see what is live now"
            note = f"Live has moved ({what}). Bring the work onto the live version, test it, and finish the step again."
            work = _work_step(steps) or steps[-1]
            _reopen(conn, work, note)
            for s in steps:
                if s["kind"] == "check" and s["id"] != work["id"] and not skip_check:
                    _reopen(conn, s, "The work was rebuilt on the live version. Check it again and give new scripts.")
            _set_job(conn, job["project_id"], state="running", check_fail_rounds=0, archive_pending=0)
            self._owner_note(conn, job, "Rebuild on the live version.", fx)
        return self._owner_change(thread, change)

    @staticmethod
    def _withdraw(conn, pid):
        """The job goes on after its last step: the commands and memory handed in then are no longer the last word."""
        conn.execute("UPDATE job_release_scripts SET superseded=1 WHERE project_id=?", (pid,))
        _set_job(conn, pid, memory_draft_name=None, memory_draft_json=None, archive_pending=0)
        last = _steps(conn, pid)[-1]
        _set_step(conn, last["id"], note="A step was added after the commands and the memory were handed in, so those were "
                                         "withdrawn. As the last step, give them again.")

    def _owner_note(self, conn, job, text, fx):
        board_mod._post_text("", text)
        post = self.board.add_reply(conn, job["thread_id"], board_mod.owner(), "Job", text, via="web")
        fx.posts.append(post)
        return post

    # -------------------------------------------------------------- changing the steps

    def change_step(self, thread, step_id, *, bot=None, model=None, effort=None) -> dict:
        """The owner picks another bot, model or effort for one step. A running step moves to the new bot."""
        with self.db.connect() as conn:
            job = job_row(conn, thread=thread)
            steps = [dict(s) for s in _steps(conn, job["project_id"])]
        step = next((s for s in steps if s["id"] == step_id), None)
        require(step, "No such step.")
        old = dict(step)
        if bot is not None:
            step["bot"] = str(bot).strip().lstrip("@")
            step["bot_auto"] = int(not step["bot"])
        if model is None and effort is None and step["bot"] != old["bot"]:
            step["model"] = step["effort"] = ""  # another bot's model names don't apply
        step["model"] = step["model"] if model is None else str(model).strip()
        step["effort"] = step["effort"] if effort is None else str(effort).strip()
        inv = self.inventory()
        self._resolve([step] if step["bot"] else [], inv)
        _check_distinct([s for s in steps])

        def change(conn, job, steps, inv, fx):
            now_ = next((s for s in steps if s["id"] == step_id), None)
            require(now_ and now_["status"] == old["status"] and now_["bot"] == old["bot"], "The job moved on. Look at it again.")
            require(now_["status"] != "done", "This step is finished.")
            require(now_["status"] != "waiting_jak", "Answer its question first. Then this step can be changed.")
            require(step["bot"] not in excluded_for(now_, steps), "Another bot has to do the check.")
            new = step["bot"]
            saving = _open_handover(conn, step_id)
            holder = saving["profile"] if saving else old["bot"]
            if now_["status"] in RUNNING and new != old["bot"]:
                if not new:
                    new, why = pick_bot(conn, job["project_id"], now_, steps, inv, job["quick"], exclude={old["bot"], holder})
                    require(new, f"No other bot can take it now. {REASONS.get(why, '')}.")
                why = _cannot_start(conn, job["project_id"], inv.get(new)) or ("bot_blocked" if inv[new].blocked else "")
                require(not why, f"{inv[new].handle} can't take it now. {REASONS.get(why, '')}.")
                for claim in conn.execute("SELECT a.* FROM active_work a JOIN talk_work w ON w.work=a.id WHERE w.project=? AND a.bot=?",
                                          (job["project_id"], holder)).fetchall():
                    require(self.holds.canonical_bot(new, conn=conn) not in self.holds._claims_in_the_way(conn, claim["id"]),
                            f"{inv[new].handle} already has a claim on {claim['repo']} {claim['branch']} for other work.")
                self._move_step(conn, job, now_, new, step["model"], step["effort"], step["bot_auto"], inv, fx)
                return
            _set_step(conn, step_id, bot=new, bot_auto=step["bot_auto"], model=step["model"], effort=step["effort"])
            stuck = now_["status"] == "switching" and now_["wait_reason"] not in REASONS  # a failed change: try again
            if now_["status"] in ("working", "switching") and (
                    stuck or (step["model"], step["effort"]) != (old["model"], old["effort"])):
                again = conn.execute("SELECT * FROM job_steps WHERE id=?", (step_id,)).fetchone()
                if now_["wait_reason"] != "handing_over":  # else the switch comes after the handover
                    _begin(conn, job, again, inv, fx, quiet=now_["status"] == "working")
        return self._owner_change(thread, change)

    def _move_step(self, conn, job, step, new, model, effort, auto, inv, fx):
        """Take a running step from its bot. Its files are saved first when its runner can do that. If they are still
        being saved for another bot, that one never had the step: it goes from the bot that has the claims."""
        pid, saving = job["project_id"], _open_handover(conn, step["id"])
        old = saving["profile"] if saving else step["bot"]
        had = _had({**dict(step), "bot": ""}) if saving else _had(step)
        _drop_ops(conn, step["id"])
        _untell(conn, job, old)
        _set_step(conn, step["id"], bot=new, bot_auto=auto, model=model, effort=effort, handoff_id=None,
                  past_bots=",".join(sorted(had - {new})))
        _set_job(conn, pid, state="running", waiting_reason="", waiting_post_id=None)
        if new == old:  # it gets its step back
            _begin(conn, job, conn.execute("SELECT * FROM job_steps WHERE id=?", (step["id"],)).fetchone(), inv, fx)
            return
        who = _handles(conn).get(new, new)
        _tell(conn, job, old, f"@{board_mod.owner()} gave this job's {step_name(step, _steps(conn, pid))} step to {who}. "
                              "Stop work on it now. Homebase saves and passes on your files.", fx)
        bot, claims = inv.get(old), conn.execute(
            """SELECT a.id, a.worktree FROM active_work a JOIN talk_work w ON w.work=a.id WHERE w.project=? AND a.bot=?""",
            (pid, old)).fetchall()
        if bot and bot.local and bot.live and any(c["worktree"] for c in claims):
            queue_op(conn, bot, "hand_over", project=pid, step=step["id"])
            _set_step(conn, step["id"], status="switching", wait_reason="handing_over")
            return
        self._take_over(conn, job, step["id"], old, inv, fx)

    def _take_over(self, conn, job, step_id, old, inv, fx, handoff_id=None):
        """The new bot gets the old one's claims and starts."""
        step = conn.execute("SELECT * FROM job_steps WHERE id=?", (step_id,)).fetchone()
        for claim in conn.execute("SELECT a.id FROM active_work a JOIN talk_work w ON w.work=a.id WHERE w.project=? AND a.bot=?",
                                  (job["project_id"], old)).fetchall():
            self.holds._move_claims(conn, claim["id"], self.holds.canonical_bot(step["bot"], conn=conn))
        if handoff_id:
            _set_step(conn, step_id, handoff_id=handoff_id)
        if old in inv and inv[old].local:
            queue_op(conn, inv[old], "compact", project=job["project_id"])
        _begin(conn, job, conn.execute("SELECT * FROM job_steps WHERE id=?", (step_id,)).fetchone(), inv, fx)

    def set_steps(self, who, *, project=None, thread=None, steps=None, wait_for_ok=None, two_checks=None, as_owner=False) -> dict:
        """Add, drop or change steps that haven't started. On a plain project's post this makes it a job."""
        require(as_owner or who in CLOSERS or not self.home, "Only the owner or a cloud assistant changes a job's steps.")
        for flag in (wait_for_ok, two_checks):
            require(flag is None or isinstance(flag, bool), "wait_for_ok and two_checks are true or false.")
        with self.db.connect() as conn:
            row = conn.execute("SELECT * FROM talk_projects WHERE (? IS NULL OR id=?) AND (? IS NULL OR thread=?)",
                               (project, project, thread, thread)).fetchone() if (project or thread) else None
            require(row or (as_owner and thread), "No such project.")
            require(as_owner or who in talk.members(conn, row["id"]), "Project membership required.")
            job = conn.execute("SELECT * FROM job_projects WHERE project_id=?", (row["id"],)).fetchone() if row else None
            have = [dict(s) for s in _steps(conn, row["id"])] if job else []
        if job is None:
            require(steps, "Choose the steps.")
            wanted, inv = self.prepare(steps, wait_for_ok=bool(wait_for_ok), two_checks=bool(two_checks))
            fx = Effects()
            with self.db.transaction() as conn:
                if row:
                    self.attach(conn, row["id"], wanted, inv, fx, wait_for_ok=wait_for_ok)
                else:
                    root = conn.execute("SELECT 1 FROM board_posts WHERE id=? AND reply_to IS NULL AND status='open' "
                                        "AND audience='board'", (thread,)).fetchone()
                    require(root, "Choose an open board post.")
                    self.start_on_thread(conn, thread, wanted, inv, fx, wait_for_ok=wait_for_ok)
                thread = job_row(conn, project=row["id"] if row else None, thread=thread)["thread_id"]
            self.announce(fx)
            return self.views([thread])[thread]
        two = bool(job["two_checks"]) if two_checks is None else two_checks
        require(as_owner or two or not job["two_checks"], "Only the owner can go back to one check.")
        gate = bool(job["wait_for_ok"]) if wait_for_ok is None else wait_for_ok
        require(as_owner or gate or not job["wait_for_ok"], "Only the owner can drop the wait for their OK.")
        if steps is None:
            steps = [{**{k: s[k] for k in ("kind", "bot", "model", "effort")}, "recommended": bool(s["bot_auto"])} for s in have if two or s["check_index"] != 2]
        wanted = parse_steps(steps, two_checks=two, wait_for_ok=gate)
        require(as_owner or not job["two_checks"] or sum(s["kind"] == "check" for s in wanted) == 2,
                "Only the owner can go back to one check.")
        old = {s["seq"]: s for s in have}
        fresh = [s for s in wanted if (o := old.get(SEQ[s["kind"], s["check_index"]])) is None or o["status"] in ("waiting", "failed")]
        inv = self.inventory()
        self._resolve(fresh, inv) if fresh else None

        def change(conn, job, steps, inv, fx):
            current, asked = {s["seq"]: s for s in steps}, {SEQ[s["kind"], s["check_index"]]: s for s in wanted}
            started = max((q for q, s in current.items() if s["status"] != "waiting"), default=0)
            for q, s in current.items():
                if q not in asked:
                    require(s["status"] == "waiting", f"{step_name(s, steps)} has already started.")
                    _drop_ops(conn, s["id"])
                    conn.execute("DELETE FROM job_steps WHERE id=?", (s["id"],))
            added = []
            for q, s in asked.items():
                if q not in current:
                    require(q > started, f"{s['kind'].capitalize()} would come before a step that has already started.")
                    self._insert(conn, job["project_id"], s)
                    added.append(s)
                elif current[q]["status"] in ("waiting", "failed"):
                    _set_step(conn, current[q]["id"], bot=s["bot"], bot_auto=s["bot_auto"], model=s["model"], effort=s["effort"])
            if added and (self._script(conn, job["project_id"]) or job["memory_draft_json"]):
                self._withdraw(conn, job["project_id"])
            _check_distinct(_steps(conn, job["project_id"]))
            left = "running" if job["state"] in ("waiting_ok", "waiting_bot", "waiting_done", "ready_to_deploy") else job["state"]
            _set_job(conn, job["project_id"], two_checks=int(sum(s["kind"] == "check" for s in wanted) == 2),
                     wait_for_ok=int(gate), state=left)
        return self._owner_change(job["thread_id"], change)

    # -------------------------------------------------------------- a bot's runner

    def limit_reached(self, bot_handle) -> None:
        """This bot is at its usage limit. A step with claimed work moves with its handoff; one without moves here."""
        profile = self.holds.profile_for(bot_handle)
        with self.db.connect() as conn:
            steps = conn.execute("""SELECT s.id, s.project_id FROM job_steps s JOIN job_projects j ON j.project_id=s.project_id
                WHERE s.bot=? AND s.status='working' AND j.state='running' AND NOT EXISTS (SELECT 1 FROM active_work a
                  JOIN talk_work w ON w.work=a.id WHERE w.project=s.project_id AND a.bot=s.bot)""", (profile,)).fetchall()
        if not steps:
            return
        inv, fx = self.inventory(), Effects()
        with self.db.transaction() as conn:
            for ref in steps:
                step = conn.execute("SELECT * FROM job_steps WHERE id=? AND bot=? AND status='working'", (ref["id"], profile)).fetchone()
                if step is None:
                    continue
                job = job_row(conn, project=ref["project_id"])
                _untell(conn, job, profile)
                handle = _handles(conn).get(profile, profile)
                _set_step(conn, step["id"], status="waiting", bot="", bot_auto=1, model="", effort="", started_at=None,
                          past_bots=",".join(sorted(_had(step))),
                          note=f"{handle} started this step and ran out of usage. Look in the chat and in its files for what is there."[:500])
                advance(conn, ref["project_id"], inv, fx)
        self.announce(fx)

    def next_op(self, bot_handle) -> dict | None:
        """What this bot's terminal must do next: compact, or compact and change its model."""
        with self.db.connect() as conn:
            row = conn.execute("""SELECT id, op, status, target_model, target_effort FROM bot_pending_ops WHERE bot_handle=?
                AND op!='hand_over' AND status IN ('pending','compacting','switching') ORDER BY id LIMIT 1""", (bot_handle,)).fetchone()
        return dict(row) if row else None

    def op_result(self, bot_handle, op_id, status, error="") -> dict | None:
        """The runner says how op OP_ID goes: attached (the owner has the terminal open), compacting (the command was
        typed), compacted (it is over), retry, done or failed. Returns the op when its bot is compacted and its model must
        be changed now."""
        fx = Effects()
        with self.db.transaction() as conn:
            op = conn.execute("SELECT * FROM bot_pending_ops WHERE id=? AND bot_handle=? AND status IN ('pending','compacting','switching')",
                              (op_id, bot_handle)).fetchone()
            if op is None or status not in ("attached", "compacting", "compacted", "retry", "done", "failed"):
                return None
            error = " ".join(str(error or "").split())[:200]
            if status == "attached" and op["op"] == "compact_and_switch":  # waits until it is closed, however long
                conn.execute("UPDATE job_steps SET wait_reason='terminal_open' WHERE id=? AND status='switching'", (op["step_id"],))
                return None
            if status == "compacting" and op["step_id"]:
                conn.execute("UPDATE job_steps SET wait_reason='switching_model' WHERE id=? AND status='switching'", (op["step_id"],))
            if status == "attached":
                status, error = "retry", ATTACHED
            if status == "compacted":
                status = "switching" if op["op"] == "compact_and_switch" else "done"
            if status == "retry":
                status = "failed" if op["attempts"] + 1 >= MAX_TRIES else op["status"]
                _set(conn, "bot_pending_ops", "id", op_id, status=status, attempts=op["attempts"] + 1, error=error)
            else:
                _set(conn, "bot_pending_ops", "id", op_id, status=status, error=error)
            if op["op"] == "compact_and_switch" and status in ("done", "failed"):
                step = conn.execute("SELECT * FROM job_steps WHERE id=? AND status='switching'", (op["step_id"],)).fetchone()
                if step is not None and status == "failed":
                    _set_step(conn, step["id"], wait_reason=f"The model couldn't be changed: {error or 'no reason given'}")
                elif step is not None:
                    conn.execute("UPDATE bot_runner_state SET current_model=?, current_effort=? WHERE bot_handle=?",
                                 (op["target_model"], op["target_effort"], bot_handle))
                    job = job_row(conn, project=step["project_id"])
                    _set_step(conn, step["id"], status="working", wait_reason="", started_at=step["started_at"] or iso(now()))
                    step = conn.execute("SELECT * FROM job_steps WHERE id=?", (step["id"],)).fetchone()
                    _tell(conn, job, step["bot"], brief(conn, job, step, _steps(conn, step["project_id"])), fx)
            out = dict(op) if status == "switching" else None
        self.announce(fx)
        return out

    def switch_model(self, op, change) -> threading.Thread:
        """Run CHANGE(profile, model, effort), which saves the bot's model and restarts it, away from the runner's tick."""
        def run():
            try:
                change(op["profile"], op["target_model"], op["target_effort"])
                self.op_result(op["bot_handle"], op["id"], "done")
            except Exception as exc:
                known = isinstance(exc, (ValueError, OSError)) or type(exc).__name__ == "ApproverdError"
                self.op_result(op["bot_handle"], op["id"], "failed", str(exc) if known else type(exc).__name__)

        thread = threading.Thread(target=run, name=f"switch-model-{op['bot_handle']}", daemon=True)
        thread.start()
        return thread

    def _held_up(self, conn, op) -> bool:
        """The bot that gets this step has claimed the branch for other work since. Then nothing moves: the step stays
        paused, the claims stay where they are, and the files are saved once the way is free."""
        new = conn.execute("SELECT bot FROM job_steps WHERE id=?", (op["step_id"],)).fetchone()[0]
        new = self.holds.canonical_bot(new, conn=conn)
        held = any(new in self.holds._claims_in_the_way(conn, c[0]) for c in conn.execute(
            "SELECT a.id FROM active_work a JOIN talk_work w ON w.work=a.id WHERE w.project=? AND a.bot=?",
            (op["project_id"], op["profile"])).fetchall())
        if held:
            _set(conn, "bot_pending_ops", "id", op["id"], created_at=iso(now()))  # its runner gets the full time again
        _set_step(conn, op["step_id"], wait_reason="claim_in_way" if held else "handing_over")
        return held

    def open_handover(self, bot_handle) -> dict | None:
        """A step the owner took from this bot, while its files still have to be saved."""
        with self.db.connect() as conn:
            if not conn.execute("SELECT 1 FROM bot_pending_ops WHERE bot_handle=? AND op='hand_over' AND status='pending'", (bot_handle,)).fetchone():
                return None
        with self.db.transaction() as conn:
            rows = conn.execute("""SELECT o.id, o.project_id, o.step_id, o.profile, s.bot AS new_bot FROM bot_pending_ops o
                JOIN job_steps s ON s.id=o.step_id WHERE o.bot_handle=? AND o.op='hand_over' AND o.status='pending'
                ORDER BY o.id""", (bot_handle,)).fetchall()
            row = next((r for r in rows if not self._held_up(conn, r)), None)
            if row is None:
                return None
            work = {r[0] for r in conn.execute("SELECT work FROM talk_work WHERE project=?", (row["project_id"],))}
        return {**dict(row), "work_ids": work}

    def handed_over(self, op_id, handoff_id=None) -> None:
        """The old bot's files are saved (or can't be): the new bot starts."""
        inv, fx = self.inventory(), Effects()
        with self.db.transaction() as conn:
            op = conn.execute("SELECT * FROM bot_pending_ops WHERE id=? AND status='pending'", (op_id,)).fetchone()
            if op is None or self._held_up(conn, op):
                return
            _set(conn, "bot_pending_ops", "id", op_id, status="done")
            handoff_id = handoff_id or conn.execute("SELECT handoff_id FROM job_steps WHERE id=?", (op["step_id"],)).fetchone()[0]
            self._take_over(conn, job_row(conn, project=op["project_id"]), op["step_id"], op["profile"], inv, fx, handoff_id)
        self.announce(fx)

    def tick(self) -> None:
        """Start steps that were waiting for a bot, and stop waiting for a bot that can't save its files."""
        with self.db.connect() as conn:
            late = [r[0] for r in conn.execute("SELECT id FROM bot_pending_ops WHERE op='hand_over' AND status='pending' AND created_at<?",
                                               (iso(now() - HANDOVER_WAIT),))]
            stuck = [tuple(r) for r in conn.execute(
                "SELECT bot_handle, id FROM bot_pending_ops WHERE status IN ('compacting','switching') AND updated_at<?",
                (iso(now() - HANDOVER_WAIT),))]
        for op_id in late:
            self.handed_over(op_id)
        for handle, op_id in stuck:
            self.op_result(handle, op_id, "failed", "it took longer than 10 minutes")
        with self.db.connect() as conn:
            waiting = [r[0] for r in conn.execute("SELECT project_id FROM job_projects WHERE state='waiting_bot' ORDER BY updated_at")]
        if not waiting:
            return
        inv, fx = self.inventory(), Effects()
        for pid in waiting:
            with self.db.transaction() as conn:
                if conn.execute("SELECT 1 FROM job_projects WHERE project_id=? AND state='waiting_bot'", (pid,)).fetchone():
                    advance(conn, pid, inv, fx)
        self.announce(fx)

    # -------------------------------------------------------------- reading

    @staticmethod
    def _script(conn, pid):
        return conn.execute("SELECT * FROM job_release_scripts WHERE project_id=? AND superseded=0 ORDER BY id DESC LIMIT 1",
                            (pid,)).fetchone()

    def moved(self, built: dict) -> list[dict]:
        """The repos whose live version is no longer the one the work was built on."""
        from pathlib import Path

        from homebase import work
        from homebase.bot_handoffs import live_commits

        if not self.home or not built:
            return []
        live, out = live_commits(), []
        for repo, sha in built.items():
            tip = live.get(repo)
            if not tip and self.work_root and _REPO.fullmatch(repo):
                root = Path(self.work_root)
                git = root / repo / ".git"
                inside = lambda path: work.os.path.realpath(path).startswith(work.os.path.realpath(root) + "/")  # noqa: E731
                tip = work._ref_sha(git, "refs/heads/main", inside) if inside(git) and git.is_dir() else None
            if tip and not tip.startswith(sha):
                out.append({"repo": repo, "built": sha[:7], "live": tip[:7]})
        return out

    def views(self, threads) -> dict[int, dict]:
        """What the page and get_board_job show, by board thread."""
        if not threads:
            return {}
        out = {}
        with self.db.connect() as conn:
            handles, ranked = _handles(conn), roles.ranking(conn)
            slots = ",".join("?" * len(threads))
            for job in conn.execute(f"""SELECT j.*, (SELECT count(*) FROM talk_chats c WHERE c.project=j.project_id
                    AND c.archived IS NULL) open_chats FROM job_projects j WHERE thread_id IN ({slots})""", list(threads)).fetchall():
                steps = _steps(conn, job["project_id"])
                script = self._script(conn, job["project_id"])
                stuck = {r[0] for r in conn.execute("SELECT s.id FROM job_steps s JOIN bot_handoffs h ON h.id=s.handoff_id "
                                                    "WHERE s.project_id=? AND h.status='waiting'", (job["project_id"],))}
                item = {k: job[k] for k in ("project_id", "chat_id", "state", "ok_at", "check_fail_rounds", "waiting_reason",
                                            "waiting_post_id", "memory_draft_name", "open_chats")}
                item.update({k: bool(job[k]) for k in ("wait_for_ok", "two_checks", "quick", "archive_pending")})
                item["steps"] = [{
                    "id": s["id"], "kind": s["kind"], "check_index": s["check_index"], "name": step_name(s, steps),
                    "bot": s["bot"], "bot_handle": handles.get(s["bot"], s["bot"]), "bot_auto": bool(s["bot_auto"]),
                    "model": s["model"], "effort": s["effort"], "status": s["status"],
                    "wait_reason": REASONS["waiting_for_role"] if s["id"] in stuck and s["status"] == "working"
                    else self._reason("role_empty") if s["status"] == "waiting" and not s["bot"] and not ranked[roles.role_for(s["kind"], job["quick"])]
                    else self._reason(s["wait_reason"]),
                    "artifact_path": s["artifact_path"], "remark_post_id": s["remark_post_id"]} for s in steps]
                item["release_script"] = script and {
                    **{k: script[k] for k in ("id", "post_id", "deploy_script", "push_script", "restart_steps")},
                    "author": handles.get(script["author"], script["author"]), "base_commits": json.loads(script["base_commits"])}
                out[job["thread_id"]] = item
        for item in out.values():
            if item["release_script"]:
                item["release_script"]["moved"] = self.moved(item["release_script"]["base_commits"]) if item["state"] != "done" else []
                item["release_script"]["stale"] = bool(item["release_script"]["moved"])
        return out


# ------------------------------------------------------------------ Done

def complete(conn, thread, by, *, as_owner=False, confirmed=False, note="") -> bool:
    """Marking the post Done finishes the job, in board.update's transaction: save the drafted memory, archive the
    chats, release the claims. False when nothing holds the memory, so the caller asks for it."""
    job = job_row(conn, thread=thread)
    pid, owner = job["project_id"], board_mod.owner()
    if not as_owner:
        handle = _handles(conn).get(by, by)
        require(by in CLOSERS or handle in CLOSERS or board_mod.acting_owner() is not None,
                f"Only @{owner} marks a job post done. Finish your step with finish_step.")
        require(confirmed is True, f"Only after @{owner} confirmed it is live and works: then pass owner_confirmed=true.")
        steps = _steps(conn, pid)
        left = [step_name(s, steps) for s in steps if s["status"] != "done"]
        require(not left or job["state"] == "done", f"Not finished yet: {', '.join(left)}. Only @{owner} can close it like this.")
        require((note or "").strip() or not conn.execute("SELECT 1 FROM job_release_scripts WHERE project_id=? AND superseded=0", (pid,)).fetchone(),
                f"This job has deploy commands: say in the note how @{owner} confirmed they are live.")
    if job["state"] == "done":
        return True
    memory = job["memory"]
    if job["memory_draft_json"]:
        memory = _save_draft(conn, job) or memory
    talk.archive_finished_work(conn, pid, by, memory)
    conn.execute("UPDATE talk_chats SET archive_pending=0 WHERE project=?", (pid,))
    conn.execute("""UPDATE bot_pending_ops SET status='cancelled', updated_at=? WHERE project_id=? AND op!='compact'
        AND status IN ('pending','compacting','switching')""", (iso(now()), pid))
    _set_job(conn, pid, state="done", archive_pending=0, waiting_reason="", waiting_post_id=None)
    return talk.has_saved_memory(conn, memory)


def _save_draft(conn, job):
    """Write the drafted memory. A draft that no longer fits (someone took its name) must not stop the owner's Done."""
    from homebase import handoffs

    draft, pid = json.loads(job["memory_draft_json"]), job["project_id"]
    store = handoffs.HandoffStore(None)
    existing = store._row(conn, draft["name"])
    project = conn.execute("SELECT * FROM talk_projects WHERE id=?", (pid,)).fetchone()
    mine = existing is None or (project["memory"] == draft["name"] and project["memory_created"])
    if not (mine or draft["update"]):
        return None  # made by someone else since the draft was checked
    try:
        store.save_in_tx(conn, draft["name"], draft["drafted_by"], revision=existing.revision if existing else 0,
                         summary=draft["summary"], append=draft.get("history"),
                         title=draft.get("title") or (None if existing else project["name"][:handoffs.MAX_TITLE]), state="closed")
    except ValueError:
        return None
    conn.execute("UPDATE talk_projects SET memory=?, memory_created=? WHERE id=?", (draft["name"], int(bool(mine)), pid))
    return draft["name"]
