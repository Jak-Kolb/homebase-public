"use strict";
const form = document.getElementById("connect");
const statusLine = document.getElementById("status");
let csrf;
async function refresh() {
  const response = await fetch("/api/bots");
  if (!response.ok) throw Error("Could not load bots. Sign in as the setup owner.");
  const result = await response.json();
  csrf = result.csrf;
  const list = document.getElementById("bots");
  list.replaceChildren();
  for (const bot of result.bots) {
    const row = document.createElement("li");
    row.className = "bt-bot";
    const handle = document.createElement("span");
    handle.className = "bt-handle";
    handle.textContent = "@" + bot.handle;
    const adapter = document.createElement("span");
    adapter.className = "bt-adapter";
    adapter.textContent = bot.adapter;
    row.append(handle, adapter, pill(bot.state === "ready" ? "ok" : "warn", bot.state));
    const buttons = document.createElement("span");
    buttons.className = "bt-buttons";
    row.append(buttons);
    if (bot.state === "ready") {
      for (const action of ["start", "stop"]) {
        const button = document.createElement("button");
        button.textContent = action === "start" ? "Start" : "Stop";
        button.className = "secondary small";
        button.onclick = () => change(action, {generation: bot.generation});
        buttons.append(button);
      }
    }
    if (["ready", "removing", "pending", "rollback"].includes(bot.state)) {
      const remove = document.createElement("button");
      remove.textContent = bot.state === "ready" ? "Disconnect" : "Clean up batch";
      remove.className = "danger small";
      remove.onclick = async () => {
        const prompt = ["pending", "rollback"].includes(bot.state)
          ? "Remove all workspaces created by this unfinished batch?"
          : `Disconnect @${bot.handle} and permanently remove its managed workspace and files?`;
        if (confirm(prompt)) {
          await change("disconnect", {handle: bot.handle, generation: bot.generation});
        }
      };
      buttons.append(remove);
    }
    list.append(row);
  }
}
async function change(action, body) {
  try {
    const response = await fetch("/api/bots/" + action, {method: "POST",
      headers: {"Content-Type": "application/json", "X-Bot-CSRF": csrf}, body: JSON.stringify(body)});
    if (!response.ok) throw Error((await response.json()).error || "Request refused.");
    statusLine.className = "status good";
    statusLine.textContent = ({connect: "Workspace ready.", disconnect: "Disconnected.", start: "Runner started.", stop: "Runner stopped."})[action];
  } catch (error) {
    statusLine.className = "status bad";
    statusLine.textContent = error.message;
  }
  await refresh().catch(error => { statusLine.textContent = error.message; });
}
form.onsubmit = async event => {
  event.preventDefault();
  await change("connect", {bots: [Object.fromEntries(new FormData(form))]});
};
refresh().catch(error => { statusLine.textContent = error.message; });
// ---------------------------------------------------------------- health strip (display only)
const GROUPS = [["unit", "Services and timers"], ["agent", "Agents"], ["drift", "Drift"]];
const PILL = {"ok": ["ok", "ok"], "warn": ["warn", "warn"], "fail": ["fail", "fail"], "needs root": ["root", "root"]};
const EASTERN = new Intl.DateTimeFormat("en-US", {timeZone: "America/New_York", month: "short", day: "numeric",
  hour: "numeric", minute: "2-digit", timeZoneName: "short"});
function pill(kind, text) {
  const span = document.createElement("span");
  span.className = "bt-pill " + kind;
  span.textContent = text;
  return span;
}
function ago(date) {
  const minutes = Math.round((Date.now() - date.getTime()) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  const hours = Math.round(minutes / 60);
  if (hours < 48) return `${hours} h ago`;
  return `${Math.round(hours / 24)} days ago`;
}
// Agent rows say "last activity <ISO time>" (UTC when no zone is given); show Eastern time plus "3 h ago".
// Timer rows already carry systemd's local times and are left as they are.
const ISO = /\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?/;
function message(text, isAgent) {
  const cell = document.createElement("span");
  cell.className = "bt-msg";
  const match = isAgent ? text.match(ISO) : null;
  const date = match && new Date(/(Z|[+-]\d{2}:?\d{2})$/.test(match[0]) ? match[0] : match[0] + "Z");
  if (!match || isNaN(date)) {
    cell.textContent = text;
    return cell;
  }
  const time = document.createElement("time");
  time.dateTime = date.toISOString();
  time.title = match[0];
  time.textContent = `${EASTERN.format(date)} (${ago(date)})`;
  cell.append(text.slice(0, match.index), time, text.slice(match.index + match[0].length));
  return cell;
}
function group(title, rows) {
  const box = document.createElement("div");
  box.className = "bt-group";
  const head = document.createElement("h3");
  const problems = rows.filter(row => row.status !== "ok").length;
  const count = document.createElement("span");
  count.className = "bt-count";
  count.textContent = problems ? `${problems} of ${rows.length} need a look` : `${rows.length} ok`;
  head.append(title, count);
  const list = document.createElement("ul");
  list.className = "bt-rows";
  list.append(...rows.map(row => {
    const item = document.createElement("li");
    item.className = "bt-row";
    const name = document.createElement("span");
    name.className = "bt-name";
    if (row.kind === "unit") {
      const code = document.createElement("code");
      code.textContent = row.name;
      name.append(code);
    } else {
      name.textContent = row.name;
    }
    const [kind, label] = PILL[row.status] || ["", row.status];
    const status = pill(kind, label);
    status.title = row.status;
    item.append(status, name, message(row.message, row.kind === "agent"));
    return item;
  }));
  box.append(head, list);
  return box;
}
async function health() {
  const summary = document.getElementById("health-summary");
  const holder = document.getElementById("health-rows");
  try {
    const response = await fetch("/api/health/strip");
    if (!response.ok) throw Error("Health is shown to the setup owner.");
    const result = await response.json();
    const warnings = result.rows.filter(row => row.status === "warn").length;
    summary.className = "bt-summary " + (!result.green ? "fail" : warnings ? "warn" : "ok");
    summary.textContent = !result.green ? "Something failed. See the red rows."
      : warnings ? `No failures, ${warnings} warning${warnings === 1 ? "" : "s"}` : "All green";
    const known = GROUPS.map(g => g[0]);
    const sections = [...GROUPS, ...[...new Set(result.rows.map(r => r.kind))].filter(k => !known.includes(k)).map(k => [k, k])];
    holder.replaceChildren(...sections
      .map(([kind, title]) => [title, result.rows.filter(row => row.kind === kind)])
      .filter(([, rows]) => rows.length)
      .map(([title, rows]) => group(title, rows)));
  } catch (error) {
    summary.className = "bt-summary";
    summary.textContent = error.message;
  }
}
health();
setInterval(health, 60000);
