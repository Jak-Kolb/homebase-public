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
    row.append(document.createTextNode(`@${bot.handle} · ${bot.adapter} · ${bot.state} `));
    if (bot.state === "ready") {
      for (const action of ["start", "stop"]) {
        const button = document.createElement("button");
        button.textContent = action === "start" ? "Start" : "Stop";
        button.onclick = () => change(action, {generation: bot.generation});
        row.append(button);
      }
    }
    if (["ready", "removing", "pending", "rollback"].includes(bot.state)) {
      const remove = document.createElement("button");
      remove.textContent = bot.state === "ready" ? "Disconnect" : "Clean up batch";
      remove.onclick = async () => {
        const prompt = ["pending", "rollback"].includes(bot.state)
          ? "Remove all workspaces created by this unfinished batch?"
          : `Disconnect @${bot.handle} and permanently remove its managed workspace and files?`;
        if (confirm(prompt)) {
          await change("disconnect", {handle: bot.handle, generation: bot.generation});
        }
      };
      row.append(remove);
    }
    list.append(row);
  }
}
async function change(action, body) {
  try {
    const response = await fetch("/api/bots/" + action, {method: "POST",
      headers: {"Content-Type": "application/json", "X-Bot-CSRF": csrf}, body: JSON.stringify(body)});
    if (!response.ok) throw Error((await response.json()).error || "Request refused.");
    statusLine.textContent = ({connect: "Workspace ready.", disconnect: "Disconnected.", start: "Runner started.", stop: "Runner stopped."})[action];
  } catch (error) {
    statusLine.textContent = error.message;
  }
  await refresh().catch(error => { statusLine.textContent = error.message; });
}
form.onsubmit = async event => {
  event.preventDefault();
  await change("connect", {bots: [Object.fromEntries(new FormData(form))]});
};
refresh().catch(error => { statusLine.textContent = error.message; });
async function health() {
  const summary = document.getElementById("health-summary");
  const list = document.getElementById("health-rows");
  try {
    const response = await fetch("/api/health/strip");
    if (!response.ok) throw Error("Health is shown to the setup owner.");
    const result = await response.json();
    const warnings = result.rows.filter(row => row.status === "warn").length;
    summary.textContent = !result.green ? "Something failed. See the red rows."
      : warnings ? `No failures (${warnings} warning${warnings === 1 ? "" : "s"}).` : "All green.";
    list.replaceChildren(...result.rows.map(row => {
      const item = document.createElement("li");
      item.textContent = `[${row.status}] ${row.kind} ${row.name}: ${row.message}`;
      return item;
    }));
  } catch (error) {
    summary.textContent = error.message;
  }
}
health();
setInterval(health, 60000);
