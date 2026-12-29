"use strict";
const form = document.getElementById("connect");
const adapterSelect = document.getElementById("connect-adapter");
const modelSelect = document.getElementById("connect-model");
const effortSelect = document.getElementById("connect-effort");
const scopesBox = document.getElementById("connect-scopes");
const statusLine = document.getElementById("status");
let csrf;
let catalog = {};
let sources = {};
let allScopes = ["board:read"];
let access = null;  // the one access all bots share on this machine, or null where each bot's scopes are chosen here

function fillSelect(el, items, selected) {
  el.replaceChildren();
  const list = [...items];
  if (selected && !list.includes(selected)) list.unshift(selected);
  for (const val of list) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = val;
    if (val === selected) opt.selected = true;
    el.append(opt);
  }
}

function fillModelSelect(el, info, selected, alias) {
  const all = [...(info.models || [])];
  const short = Array.isArray(info.short_models) ? info.short_models.filter(m => all.includes(m)) : [];
  const more = Array.isArray(info.more_models) ? info.more_models.filter(m => all.includes(m)) : [];
  const grouped = short.length > 0 && more.length > 0;
  const expanded = el.dataset.expanded === "1";
  let shown = grouped && !expanded ? [...short] : [...all];
  const matched = alias && selected && !all.includes(selected) && all.includes(alias) ? alias : "";
  // A saved name that is not in the CLI list stays its own first entry. The alias stays selectable.
  if (selected && !all.includes(selected) && !shown.includes(selected)) shown.unshift(selected);
  else if (grouped && !expanded && selected && all.includes(selected) && !shown.includes(selected)) shown.push(selected);
  el.replaceChildren();
  const labels = info.model_labels || {};
  for (const val of shown) {
    const opt = document.createElement("option");
    opt.value = val;
    opt.textContent = labels[val] || val;
    if (val === selected) opt.selected = true;
    el.append(opt);
  }
  if (grouped && !expanded) {
    const opt = document.createElement("option");
    opt.value = "__show_all__";
    opt.textContent = "Show all";
    el.append(opt);
  }
  el.dataset.prev = el.value || selected || "";
  el.dataset.alias = matched;
}

function connectEfforts(info) {
  return (info.efforts_by_model && info.efforts_by_model[modelSelect.value]) || info.efforts || [];
}

function syncConnectEfforts() {
  const info = catalog[adapterSelect.value] || {models: [], efforts: [], default_model: "", default_effort: ""};
  const efforts = connectEfforts(info);
  const keep = efforts.includes(effortSelect.value) ? effortSelect.value : (info.default_effort || efforts[0] || "");
  fillSelect(effortSelect, efforts, keep);
}

function syncConnectCatalog() {
  const info = catalog[adapterSelect.value] || {models: [], efforts: [], default_model: "", default_effort: ""};
  const models = info.models || [];
  modelSelect.dataset.expanded = "";
  fillModelSelect(modelSelect, info, info.default_model || models[0] || "");
  syncConnectEfforts();
}
modelSelect.onchange = () => {
  const info = catalog[adapterSelect.value] || {models: [], efforts: [], default_model: "", default_effort: ""};
  if (modelSelect.value === "__show_all__") {
    const keep = modelSelect.dataset.prev || info.default_model || "";
    modelSelect.dataset.expanded = "1";
    fillModelSelect(modelSelect, info, keep);
  } else {
    modelSelect.dataset.prev = modelSelect.value;
  }
  syncConnectEfforts();
};

function renderConnectScopes() {
  const legend = scopesBox.querySelector("legend");
  scopesBox.replaceChildren(legend);
  for (const sc of allScopes) {
    const lbl = document.createElement("label");
    lbl.className = "bt-check";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.name = "scope";
    cb.value = sc;
    if (sc === "board:read") { cb.checked = true; cb.disabled = true; }
    lbl.append(cb, " ", sc);
    scopesBox.append(lbl);
  }
}

adapterSelect.onchange = syncConnectCatalog;

function modelListInfo(bot) {
  const raw = bot.model_list || (bot.managed
    ? {models: [], efforts: [], list_error: bot.list_error || "This CLI's model list isn't there yet."}
    : (catalog[bot.adapter] || {models: [], efforts: []}));
  const models = raw.models || [];
  const list_error = raw.list_error || (!models.length ? "This CLI's model list could not be read." : "");
  return {...raw, models, list_error};
}

function buildConfigBar(bot, info = modelListInfo(bot)) {
  const bar = document.createElement("div");
  bar.className = "bt-config";
  const mSel = document.createElement("select");
  mSel.setAttribute("aria-label", "Model for " + (bot.display_name || bot.handle));
  const models = [...(info.models || [])];
  const alias = bot.model_alias || "";
  fillModelSelect(mSel, info, bot.model || info.default_model || "", alias);
  if (bot.model && models.length && !models.includes(bot.model) && !(alias && models.includes(alias))) {
    const gone = [...mSel.options].find(opt => opt.value === bot.model);
    if (gone) gone.textContent = ((info.model_labels || {})[bot.model] || bot.model) + " (unavailable)";
  }
  const eSel = document.createElement("select");
  eSel.setAttribute("aria-label", "Effort for " + (bot.display_name || bot.handle));
  const effortsFor = model => {
    const by = info.efforts_by_model || {};
    if (by[model] && by[model].length) return by[model];
    if (alias && model === bot.model && by[alias] && by[alias].length) return by[alias];
    return info.efforts || [];
  };
  fillSelect(eSel, effortsFor(bot.model || mSel.value), bot.effort || info.default_effort || "");
  mSel.onchange = () => {
    if (mSel.value === "__show_all__") {
      const keep = mSel.dataset.prev || bot.model || info.default_model || "";
      mSel.dataset.expanded = "1";
      fillModelSelect(mSel, info, keep, alias);
    } else {
      mSel.dataset.prev = mSel.value;
    }
    const efforts = effortsFor(mSel.value);
    const keep = efforts.includes(eSel.value) ? eSel.value : (info.default_effort || efforts[0] || "");
    fillSelect(eSel, efforts, keep);
  };

  const saveBtn = document.createElement("button");
  saveBtn.type = "button";
  saveBtn.className = "secondary small";
  saveBtn.textContent = "Save model";
  saveBtn.disabled = !(info.models || []).length;
  saveBtn.onclick = async () => {
    if (!confirmStop(bot)) return;
    const chosenModel = mSel.value;
    const payload = bot.managed
      ? {handle: bot.handle, generation: bot.generation, model: chosenModel, effort: eSel.value}
      : {handle: bot.handle, model: chosenModel, effort: eSel.value};
    if (await change("config", payload) && bot.managed) await showPanel(botKey(bot));
  };
  saveBtn.hidden = true;  // there is something to save once a choice changes
  bar.onchange = () => { saveBtn.hidden = false; };
  bar.append(mSel, eSel, saveBtn);
  return bar;
}

function usageText(bot) {
  if (bot.usage_status === "can't read limit") return "can't read its usage limit";
  return [bot.usage_5h != null ? bot.usage_5h + "% of 5 hours" : "", bot.usage_weekly != null ? bot.usage_weekly + "% of the week" : ""]
    .filter(Boolean).join(", ");
}

function smallButton(text, onclick, className = "secondary small") {
  const button = document.createElement("button");
  button.type = "button";
  button.className = className;
  button.textContent = text;
  button.onclick = onclick;
  return button;
}

async function confirmBusy(action, target, bot) {
  const result = await change(action, target);
  if (result && result.error && confirm("@" + (bot.display_name || bot.handle) + " looks busy (mid-task). "
      + (action === "stop" ? "Stop" : "Restart") + " it anyway?")) {
    await change(action, {...target, confirm: true});
  }
}

// ---------------------------------------------------------------- photos
let uploaded = [];  // the bots that wear an upload instead of their own picture
let photoVersion = "";
const photoFile = document.getElementById("photo-file");

function photo(name) {
  const img = document.createElement("img");
  img.className = "bt-photo";
  img.alt = "";
  img.src = "/bots/photo/" + encodeURIComponent(name) + photoVersion;
  return img;
}

function pickPhoto(name) {
  photoFile.value = "";
  photoFile.onchange = () => photoFile.files[0] && savePhoto(name, photoFile.files[0]);
  photoFile.click();
}

async function savePhoto(name, file) {
  try {
    const response = await fetch("/api/bots/photo/" + encodeURIComponent(name),
      {method: file ? "POST" : "DELETE", headers: {"X-Bot-CSRF": csrf}, body: file || undefined});
    if (!response.ok) throw Error((await response.json().catch(() => ({}))).error || "The photo wasn't saved.");
    photoVersion = "?v=" + Date.now();
    statusLine.className = "status good";
    statusLine.textContent = file ? "@" + name + " has a new photo." : "@" + name + " wears its own picture again.";
    await refresh();
  } catch (error) {
    showError(error);
  }
}

function photoButton(name) {
  const button = smallButton("", () => pickPhoto(name), "bt-photo-button");
  button.setAttribute("aria-label", "Change photo of @" + name);
  button.title = "Change photo";
  button.append(photo(name));
  return button;
}

function moreMenu(name, buttons) {
  const more = document.createElement("details");
  more.className = "more";
  const summary = document.createElement("summary");
  summary.textContent = "More";
  summary.setAttribute("aria-label", "More for @" + name);
  const menu = document.createElement("div");
  menu.className = "more-menu";
  const own = uploaded.includes(name) ? smallButton("Use its own picture", () => savePhoto(name, null)) : "";
  const last = buttons.filter(button => button.classList.contains("danger"));
  menu.append(...buttons.filter(button => !last.includes(button)), smallButton("Change photo", () => pickPhoto(name)), own, ...last);
  for (const button of menu.querySelectorAll("button")) button.className = button.classList.contains("danger") ? "bad" : "";
  more.append(summary, menu);
  return more;
}

// ---------------------------------------------------------------- setting up a bot
const STEP_NAMES = {connect: "Connect", install: "Install", signin: "Sign in", start: "Start", ready: "Ready"};
const KEYS = [["Enter", "enter"], ["Esc", "esc"], ["↑", "up"], ["↓", "down"], ["←", "left"], ["→", "right"],
  ...["1", "2", "3", "4", "5", "6", "7", "8", "9"].map(n => [n, n])];

function botKey(bot) {
  return bot.managed ? bot.generation : bot.handle;
}

function setupSteps(bot) {
  const box = document.createElement("div");
  box.className = "bt-setup" + (bot.setup.steps.ready === "done" ? " is-done" : "");
  const list = document.createElement("ol");
  list.className = "bt-steps";
  for (const [step, state] of Object.entries(bot.setup.steps)) {
    const item = document.createElement("li");
    item.className = "bt-step " + state;
    item.textContent = (state === "done" ? "✓ " : "") + STEP_NAMES[step];
    if (state === "next") item.setAttribute("aria-current", "step");
    list.append(item);
  }
  box.append(list);
  const next = Object.keys(bot.setup.steps).find(step => bot.setup.steps[step] === "next");
  const source = sources[bot.adapter] || {url: "", sites: []};
  const label = (catalog[bot.adapter] || {}).label || bot.adapter;
  const doing = {
    install: ["Install " + label, () => runStep(bot, "install"), "Runs the vendor's installer (" + source.url + ") as this bot's own user."
      + (source.sites.length ? " Also lets this bot use " + source.sites.join(" and ") + " without a size limit; the Approvals page can undo that." : "")],
    signin: ["Sign in", () => runStep(bot, "signin"), "Shows a link to open in your browser."],
    start: ["Start", async () => { if (await change("start", {generation: bot.generation})) openScreen(bot); }, "Everything is in place."],
    ready: ["Show screen", () => openScreen(bot), "Look at its first screen and answer any question it still asks."],
  }[next];
  if (doing && !bot.setup.open) {
    const line = document.createElement("div");
    line.className = "bt-next";
    const note = document.createElement("span");
    note.className = "bt-hint";
    note.textContent = doing[2];
    line.append(smallButton(doing[0], doing[1], "small"), note);
    box.append(line);
  }
  if (access) {
    const differs = bot.setup.access;
    const line = document.createElement("div");
    line.className = differs && differs.length ? "bt-hint bad" : "bt-hint";
    line.textContent = !differs ? "Access: the same as the other bots, checked during Install."
      : differs.length ? "Differs from the other bots: " + differs.join("; ")
      : "Same access as the other bots";
    box.append(line);
    return box;
  }
  const folders = Object.entries(bot.setup.isolation || {});
  const hidden = document.createElement("div");
  hidden.className = "bt-hint";
  const open = folders.filter(([, state]) => state !== "hidden").map(([path]) => path);
  hidden.textContent = !folders.length ? "Private folders: checked during Install."
    : open.length ? "Not hidden from this bot: " + open.join(", ") + ". Don't start it."
    : "Hidden from this bot: " + folders.map(([path]) => path + " ✓").join("  ");
  if (open.length) hidden.classList.add("bad");
  box.append(hidden);
  return box;
}

// One bot's live screen. The panel keeps its own elements, so a list refresh never clears a half-pasted code.
const panel = {key: "", box: document.createElement("div"), busy: false, ready: false};
panel.box.className = "bt-panel";
{
  const add = (tag, className) => {
    const el = document.createElement(tag);
    el.className = className;
    panel.box.append(el);
    return el;
  };
  panel.title = add("div", "bt-panel-title");
  panel.title.setAttribute("role", "status");
  panel.link = add("div", "bt-panel-link");
  panel.form = add("form", "bt-panel-code");
  panel.input = document.createElement("input");
  Object.assign(panel.input, {type: "password", placeholder: "Paste the code from the sign-in page", autocomplete: "off", spellcheck: false});
  panel.input.setAttribute("aria-label", "Code from the sign-in page");
  const send = document.createElement("button");
  send.className = "small";
  send.textContent = "Send code";
  panel.form.append(panel.input, send);
  panel.form.onsubmit = event => {
    event.preventDefault();
    const code = panel.input.value;
    panel.input.value = "";
    setupCall("code", panel.key, {code});
  };
  panel.reason = add("p", "bt-hint");
  panel.screen = add("pre", "bt-screen");
  panel.keys = add("div", "bt-keys");
  panel.keys.append(...KEYS.map(([text, key]) => smallButton(text, () => setupCall("key", panel.key, {key}))));
  panel.retry = smallButton("Retry", () => startStep(panel.step, panel.key));
  panel.close = smallButton("Close", async () => {
    const key = panel.key;
    hidePanel();
    await setupCall("close", key);
    await refresh().catch(showError);
  });
  add("div", "bt-keys").append(panel.retry, panel.close);
}

function packBots(list) {
  if (!list) return;
  const rows = [...list.children];
  if (!rows.length) return;
  rows.sort((a, b) => Number(a.dataset.order || 0) - Number(b.dataset.order || 0));
  const cols = getComputedStyle(list).gridTemplateColumns.split(" ").filter(s => s && s !== "none").length || 1;
  const openIndex = rows.findIndex(row => row.querySelector(":scope > .bt-panel"));
  if (cols > 1 && openIndex >= 0) {
    const r = openIndex % cols;
    if (r > 0) {
      const need = cols - r;
      if (rows.length - 1 - openIndex >= need) {
        const moved = rows.splice(openIndex + 1, need);
        rows.splice(openIndex, 0, ...moved);
      } else {
        const [openRow] = rows.splice(openIndex, 1);
        rows.splice(openIndex - r, 0, openRow);
      }
    }
  }
  const current = [...list.children];
  if (rows.some((row, i) => row !== current[i])) {
    const focused = list.contains(document.activeElement) ? document.activeElement : null;
    list.replaceChildren(...rows);
    if (focused) focused.focus();
  }
}

function hidePanel() {
  clearTimeout(panel.timer);
  panel.key = "";
  panel.input.value = "";
  panel.screen.textContent = "";
  panel.link.replaceChildren();
  panel.box.remove();
  packBots(document.getElementById("bots"));
}

function showError(error) {
  statusLine.className = "status bad";
  statusLine.textContent = error.message;
}

async function setupCall(action, bot, extra = {}) {
  try {
    const response = await fetch("/api/bots/setup/" + action, {method: "POST",
      headers: {"Content-Type": "application/json", "X-Bot-CSRF": csrf}, body: JSON.stringify({bot, ...extra})});
    if (!response.ok) throw Error((await response.json()).error || "Request refused.");
    statusLine.textContent = "";
    return true;
  } catch (error) {
    showError(error);
    return false;
  }
}

function confirmStop(bot) {
  const running = bot.managed && ((bot.setup || {}).steps || {}).start === "done";
  return !running || confirm("This stops @" + (bot.display_name || bot.handle)
    + " first, and starts it again once its checks pass. Continue?");
}

async function runStep(bot, step) {
  if (!confirmStop(bot)) return;
  await startStep(step, botKey(bot));
}

async function startStep(step, key) {
  statusLine.className = "status";
  statusLine.textContent = step === "install" ? "Checking this bot's access first…" : "Opening…";
  if (await setupCall(step, key)) await showPanel(key);
}

async function openScreen(bot) {
  await startStep("screen", botKey(bot));
}

async function showPanel(key) {
  hidePanel();
  panel.key = key;
  panel.busy = true;
  panel.ready = false;
  await refresh().catch(showError);
  await poll();
}

async function poll() {
  const key = panel.key;
  if (!key) return;
  let view = null;
  try {
    const response = await fetch("/api/bots/setup?bot=" + encodeURIComponent(key));
    if (!response.ok) throw Error("Sign in as the setup owner to see this.");
    view = (await response.json()).open;
  } catch (error) {
    showError(error);
  }
  if (panel.key !== key) return;
  if (view) drawPanel(view);
  const changed = !view || view.running !== panel.busy || view.ready !== panel.ready;
  if (!view) hidePanel();
  else {
    panel.busy = view.running;
    panel.ready = view.ready;
    panel.timer = setTimeout(poll, view.running ? 1000 : 5000);
  }
  if (changed) await refresh().catch(showError);
}

function drawPanel(view) {
  const names = {install: "Installing…", signin: "Signing in…", verify: "Checking MCP & model…", screen: "This bot's screen (read-only)"};
  panel.title.className = "bt-panel-title" + (view.running ? "" : view.ok ? " good" : " bad");
  panel.title.textContent = view.message || (view.ready ? "Ready. This bot is waiting at an empty prompt." : names[view.step]);
  if (panel.link.dataset.link !== view.link || panel.link.dataset.code !== view.code) {
    panel.link.dataset.link = view.link;
    panel.link.dataset.code = view.code;
    panel.link.replaceChildren();
    if (view.link) {
      const link = document.createElement("a");
      Object.assign(link, {href: view.link, target: "_blank", rel: "noopener noreferrer", textContent: "Open the sign-in page"});
      panel.link.append(link);
    }
    if (view.code) {
      const code = document.createElement("strong");
      code.textContent = view.code;
      panel.link.append(" and enter the code ", code);
    }
  }
  panel.form.hidden = !view.wants_code;
  // Show screen always renders the captured screen. A delivery reason sits beside it, never in its place.
  panel.screen.hidden = view.step === "screen" ? false : !view.screen;
  if (panel.screen.textContent !== (view.screen || "")) panel.screen.textContent = view.screen || "";
  const reason = view.step === "screen" ? (view.reason || "") : "";
  panel.reason.hidden = !reason;
  panel.reason.textContent = reason ? "Wake deferred: " + reason : "";
  panel.keys.hidden = !view.running || view.step === "install" || view.step === "verify";
  panel.step = view.step;
  panel.retry.hidden = view.running || view.ok;
  panel.close.textContent = view.running && view.step !== "screen" ? "Cancel" : "Close";
}

function renderCliRow(bot) {
  const row = document.createElement("li");
  row.className = "bt-bot bt-bot-col";
  const top = document.createElement("div");
  top.className = "bt-bot-top";
  const handle = document.createElement("span");
  handle.className = "bt-handle";
  handle.textContent = "@" + (bot.display_name || bot.handle);
  if (bot.display_name && bot.display_name !== bot.handle) {
    handle.title = "Profile: " + bot.handle;
  }
  const adapter = document.createElement("span");
  adapter.className = "bt-adapter";
  adapter.textContent = [(catalog[bot.adapter] || {}).label || bot.adapter, bot.held ? "on hold" : "", usageText(bot),
    bot.session_ok === false ? "no session " + bot.session + " (" + (bot.session_note || "not found") + ")" : ""].filter(Boolean).join(", ");
  adapter.title = [bot.mode || "always-on", bot.managed ? "managed here" : bot.adopted ? "managed in place" : "not managed here",
    bot.session ? "tmux session " + bot.session : ""].filter(Boolean).join(", ");
  const done = (bot.setup || {}).steps || {};
  // For a bot set up here, "ready" is the last step, not just a finished Connect.
  const rawState = bot.state !== "ready" || !done.connect ? bot.state || "existing"
    : done.ready === "done" ? "ready" : done.start === "done" ? "running" : "not running";
  const state = rawState === "active" ? "running" : rawState;
  const name = document.createElement("div");
  name.className = "bt-who";
  name.append(handle, pill(["ready", "running"].includes(state) ? "ok" : "warn", state), adapter);
  const buttons = [];
  const shown = bot.display_name || bot.handle;
  if ((bot.managed && bot.state === "ready") || bot.adopted) {
    const steps = (bot.setup || {}).steps || {};
    const target = bot.managed ? {generation: bot.generation} : {handle: bot.handle};
    if (!bot.managed || steps.install === "done" || !bot.setup) {
      buttons.push(smallButton("Start", async () => { if (await change("start", target)) openScreen(bot); }));
    }
    buttons.push(smallButton("Stop", () => bot.managed ? change("stop", target) : confirmBusy("stop", target, bot)));
    buttons.push(smallButton("Show screen", () => openScreen(bot)));
    buttons.push(smallButton("Test", () => runStep(bot, "verify")));
    buttons.push(smallButton("Sign in", () => runStep(bot, "signin")));
  }
  if (!bot.managed || bot.state === "ready") {
    const target = bot.managed ? {generation: bot.generation} : {handle: bot.handle};
    buttons.push(smallButton("Restart", () => confirmBusy("restart", target, bot)));
    buttons.push(smallButton("Compact", () => change("compact", target)));
    const hold = smallButton(bot.held ? "Unhold" : "Hold", () => change("hold", {handle: bot.handle, held: !bot.held}));
    hold.title = "A bot on hold gets no prompts and no handoffs.";
    buttons.push(hold);
  }
  if (bot.adopted) {
    const target = {handle: bot.handle};
    const remove = smallButton("Disconnect", async () => {
      if (confirm("Disconnect @" + (bot.display_name || bot.handle) + " from homebase? Its files, session and login stay."))
        await change("disconnect", target);
    }, "danger small");
    buttons.push(remove);
  }
  if (bot.managed && ["ready", "removing", "pending", "rollback"].includes(bot.state)) {
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = bot.state === "ready" ? "Disconnect" : "Clean up batch";
    remove.className = "danger small";
    remove.onclick = async () => {
      const prompt = ["pending", "rollback"].includes(bot.state)
        ? "Remove all workspaces created by this unfinished batch?"
        : "Disconnect @" + bot.handle + " and permanently remove its managed workspace and files?";
      if (confirm(prompt)) {
        await change("disconnect", {handle: bot.handle, generation: bot.generation});
      }
    };
    buttons.push(remove);
  }
  // The one thing to do next stands outside the menu; while a bot is set up, its next step is that.
  const wanted = done.connect && done.ready !== "done" ? "" : ["ready", "running"].includes(state) ? "Show screen" : "Start";
  const main = buttons.find(button => button.textContent === wanted);
  const act = document.createElement("span");
  act.className = "bt-buttons";
  if (main) act.append(main);
  act.append(moreMenu(shown, buttons.filter(button => button !== main)));
  top.append(photoButton(shown), name, act);
  row.append(top);
  if (bot.setup && bot.state === "ready") {
    row.append(setupSteps(bot));
    if (bot.setup.check_error) {
      const err = document.createElement("p");
      err.className = "bt-hint bad";
      err.textContent = bot.setup.check_error;
      row.append(err);
    }
    if (bot.setup.turn_error) {
      const failed = document.createElement("p");
      failed.className = "bt-hint bad";
      failed.textContent = "The last turn failed: " + bot.setup.turn_error;
      row.append(failed);
    }
    if ((bot.setup.waiting_sites || []).length) {
      const waiting = document.createElement("p");
      waiting.className = "bt-hint bad";
      const link = document.createElement("a");
      Object.assign(link, {href: "/approvals", textContent: "Approvals"});
      waiting.append("A network request waits for your answer on ", link, ": " + bot.setup.waiting_sites.join(", "));
      row.append(waiting);
    }
    if (bot.setup.wake_note && !(bot.waiting_messages > 0 && (bot.waiting_reason === bot.setup.wake_note || bot.unsent_message))) {
      const note = document.createElement("p");
      note.className = "bt-hint";
      note.textContent = "Wake deferred: " + bot.setup.wake_note;
      row.append(note);
    }
  }
  if (bot.waiting_messages > 0) {
    const wait = document.createElement("p");
    wait.className = "bt-hint bad";
    const count = bot.waiting_messages === 1 ? "1 message waiting" : bot.waiting_messages + " messages waiting";
    wait.textContent = bot.waiting_reason ? count + ": " + bot.waiting_reason : count;
    row.append(wait);
  }
  if (panel.key && panel.key === botKey(bot)) row.append(panel.box);
  if (!bot.managed || bot.state === "ready") {
    const info = modelListInfo(bot);
    row.append(buildConfigBar(bot, info), roleMenu(bot));
    if (info.list_error) {
      const listNote = document.createElement("p");
      listNote.className = (info.models || []).length ? "bt-hint" : "bt-hint bad";
      listNote.textContent = info.list_error;
      row.append(listNote);
    }
  }
  if (bot.permissions && (!bot.managed || bot.state === "ready")) {
    const perm = bot.permissions;
    const bar = document.createElement("div");
    bar.className = "bt-hint bt-permissions";
    const label = document.createElement("label");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.setAttribute("role", "switch");
    box.checked = perm.on;
    box.disabled = !perm.on && !perm.locked;
    box.onchange = () => change("permissions", {handle: bot.handle, on: box.checked});
    label.append(box, " No permission questions");
    const note = document.createElement("span");
    note.textContent = " · " + perm.status;
    if (perm.on && !perm.locked) note.className = "bad";
    bar.append(label, note);
    row.append(bar);
  }
  if (bot.config_note) {
    const note = document.createElement("div");
    note.className = "bt-hint";
    note.textContent = bot.config_note;
    row.append(note);
  }
  return row;
}

function drawAccess() {
  document.getElementById("access").hidden = !access;
  scopesBox.hidden = document.getElementById("connect-backchannel").hidden = !!access;
  if (!access) return;
  const warning = document.getElementById("access-warning");
  warning.textContent = access.error || access.memory || "";
  warning.className = access.error ? "bt-hint bad" : "bt-hint";
  warning.hidden = !warning.textContent;
  if (access.error) return;
  document.getElementById("access-about").textContent = "Every bot here gets the same folders (" + access.folders.join(", ")
    + "), the same rules and skills, and the same scopes: " + access.scopes.join(", ") + ".";
  document.getElementById("access-meant").replaceChildren(...access.meant.map(text => {
    const item = document.createElement("li");
    item.textContent = text;
    return item;
  }));
  const checked = Object.entries(access.checked);
  const different = checked.filter(([, lines]) => lines.length);
  const lines = different.map(([name, found]) => ["@" + name + ": " + found.join("; "), "bt-hint bad"]);
  if (checked.length && !different.length) lines.push(["No differences: " + checked.map(([name]) => "@" + name).join(", ") + " ✓", "bt-hint"]);
  document.getElementById("access-result").replaceChildren(...lines.map(([text, className]) => {
    const line = document.createElement("div");
    line.className = className;
    line.textContent = text;
    return line;
  }));
}

document.getElementById("access-check").onclick = async event => {
  const button = event.target;
  button.disabled = true;
  button.textContent = "Checking…";
  await change("check", {});
  button.disabled = false;
  button.textContent = "Check access";
};

function drawWork(entries) {
  const line = (text, className = "bt-hint") => {
    const el = document.createElement("div");
    el.className = className;
    el.textContent = text;
    return el;
  };
  const list = document.getElementById("work-list");
  if (!entries.length) {
    list.replaceChildren(line("Nobody has claimed any code right now."));
    return;
  }
  const groups = [];
  const byBot = new Map();
  for (const entry of entries) {
    if (!byBot.has(entry.bot)) {
      byBot.set(entry.bot, []);
      groups.push(entry.bot);
    }
    byBot.get(entry.bot).push(entry);
  }
  list.replaceChildren(...groups.map(bot => {
    const row = document.createElement("li");
    row.className = "bt-bot bt-bot-col";
    const head = document.createElement("div");
    head.className = "bt-bot-top";
    const handle = document.createElement("span");
    handle.className = "bt-handle";
    handle.textContent = "@" + bot;
    head.append(photo(bot), handle);
    row.append(head);
    for (const entry of byBot.get(bot)) {
      const claim = document.createElement("div");
      claim.className = "bt-claim";
      const top = document.createElement("div");
      top.className = "bt-bot-top";
      const where = document.createElement("span");
      where.className = "bt-adapter";
      where.textContent = [entry.repo, entry.branch, entry.thread, ago(new Date(entry.updated_at))].filter(Boolean).join(", ");
      const buttons = document.createElement("span");
      buttons.className = "bt-buttons";
      buttons.append(smallButton("Clear", () => {
        if (confirm("Take @" + entry.bot + "'s entry off the list? Its branch and files stay as they are.")) change("clear-work", {id: entry.id});
      }, "text small"));
      top.append(line(entry.goal, "bt-goal"), buttons);
      claim.append(top, where, line("Touches " + (entry.paths.join(", ") || "the whole repo")));
      for (const text of entry.overlaps) claim.append(line("Overlap: " + text));
      row.append(claim);
    }
    return row;
  }));
}

async function refresh() {
  const response = await fetch("/api/bots");
  if (!response.ok) throw Error("Could not load bots. Sign in as the setup owner.");
  const result = await response.json();
  uploaded = await fetch("/api/bots/photos").then(r => r.json()).then(r => r.uploaded || []).catch(() => []);
  csrf = result.csrf;
  access = result.access || null;
  drawAccess();
  drawWork(result.work || []);
  if (result.catalog) {
    const first = Object.keys(catalog).length === 0;
    // Connecting is rare: the form is open only while there is no bot yet.
    if (first) document.getElementById("connect-section").open = !(result.bots || []).length && !(result.existing_cli || []).length;
    catalog = result.catalog;
    sources = result.sources || {};
    if (first) syncConnectCatalog();
  }
  if (result.scopes && result.scopes.length) {
    allScopes = result.scopes;
    if (scopesBox.querySelectorAll("input").length === 0) renderConnectScopes();
  }
  await loadRoles();
  const open = (result.bots || []).find(bot => bot.setup && bot.setup.open);
  if (!panel.key && open) {  // the page was reloaded during a step
    panel.key = open.generation;
    panel.timer = setTimeout(poll, 0);
  }
  const list = document.getElementById("bots");
  const focused = panel.box.contains(document.activeElement) ? document.activeElement : null;
  list.replaceChildren();
  let order = 0;
  const addRow = row => { row.dataset.order = String(order++); list.append(row); };
  for (const bot of (result.bots || [])) addRow(renderCliRow(bot));
  for (const bot of (result.existing_cli || [])) addRow(renderCliRow(bot));
  for (const bot of (result.disconnected_cli || [])) {
    const row = document.createElement("li");
    row.className = "bt-bot";
    row.append(photo(bot.display_name || bot.handle), "@" + (bot.display_name || bot.handle) + " is disconnected from homebase. ");
    row.append(smallButton("Connect again", () => change("reconnect", {handle: bot.handle})));
    addRow(row);
  }
  packBots(list);
  if (focused) focused.focus();
  const cloudSec = document.getElementById("cloud-section");
  const cloudList = document.getElementById("cloud-bots");
  cloudList.replaceChildren();
  const clouds = result.cloud_bots || [];
  cloudSec.hidden = clouds.length === 0;
  for (const bot of clouds) {
    const row = document.createElement("li");
    row.className = "bt-bot";
    const handle = document.createElement("span");
    handle.className = "bt-handle";
    handle.textContent = "@" + (bot.display_name || bot.handle);
    const meta = document.createElement("span");
    meta.className = "bt-adapter";
    meta.textContent = bot.kind || "";
    if (bot.display_name && bot.display_name !== bot.handle) handle.title = "Also @" + bot.handle;
    const name = document.createElement("div");
    name.className = "bt-who";
    name.append(handle, meta);
    const act = document.createElement("span");
    act.className = "bt-buttons";
    act.append(moreMenu(bot.display_name || bot.handle, []));
    row.append(photoButton(bot.display_name || bot.handle), name, act, roleMenu(bot));
    cloudList.append(row);
  }
}

async function change(action, body) {
  try {
    const response = await fetch("/api/bots/" + action, {method: "POST",
      headers: {"Content-Type": "application/json", "X-Bot-CSRF": csrf}, body: JSON.stringify(body)});
    if (!response.ok) {
    const message = (await response.json()).error || "Request refused.";
    if (["restart", "stop"].includes(action) && message.startsWith("mid-task")) return {error: message};
    throw Error(message);
  }
    statusLine.className = "status good";
    statusLine.textContent = ({
      connect: "Connected. Next: click Install under the new bot.",
      disconnect: "Disconnected.",
      start: "Runner started.",
      stop: "Runner stopped.",
      restart: "Bot restarted.",
      compact: "Compact sent (/compact).",
      config: body.generation
        ? "Model and effort saved. A bot that is signed in is checked with them now, and starts again if it was running."
        : "Model and effort saved. Click Restart to apply.",
      scopes: "Scopes updated.",
      permissions: "Saved. Click Restart to apply.",
      check: "Access checked. Nothing was changed.",
      "clear-work": "Taken off the work list.",
      adopt: "Managed here now. Nothing was restarted.",
      release: "No longer managed here. Its own model and effort are back for its next start.",
    })[action] || "Done.";
    await refresh().catch(showError);
    return true;
  } catch (error) {
    showError(error);
  }
  await refresh().catch(showError);
}

form.onsubmit = async event => {
  event.preventDefault();
  const fd = new FormData(form);
  const scopes = ["board:read"];
  for (const cb of scopesBox.querySelectorAll("input[type=checkbox]:checked")) {
    if (!scopes.includes(cb.value)) scopes.push(cb.value);
  }
  const entry = {
    handle: fd.get("handle"),
    adapter: fd.get("adapter"),
    mode: fd.get("mode") || "always-on",
    model: fd.get("model") || "",
    effort: fd.get("effort") || "",
    purpose: fd.get("purpose") || "",
    ...(access ? {} : {backchannel: form.querySelector("input[name=backchannel]").checked, scopes}),
  };
  await change("connect", {bots: [entry]});
};
document.addEventListener("DOMContentLoaded", () => refresh().catch(showError));  // roles.js is there by then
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
  if (minutes < 60) return minutes + " min ago";
  const hours = Math.round(minutes / 60);
  if (hours < 48) return hours + " h ago";
  return Math.round(hours / 24) + " days ago";
}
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
  time.textContent = EASTERN.format(date) + " (" + ago(date) + ")";
  cell.append(text.slice(0, match.index), time, text.slice(match.index + match[0].length));
  return cell;
}
function group(title, rows) {
  const box = document.createElement("div");
  box.className = "bt-group";
  const head = document.createElement("h3");
  const problems = rows.filter(row => row.status !== "ok").length;
  head.append(title);
  const listOf = some => {
    const list = document.createElement("ul");
    list.className = "bt-rows";
    list.append(...some.map(healthRow));
    return list;
  };
  const fine = rows.filter(row => row.status === "ok");
  const rest = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = fine.length + " ok";
  rest.open = openHealth.has(title);
  rest.ontoggle = () => openHealth[rest.open ? "add" : "delete"](title);
  rest.append(summary, listOf(fine));
  box.append(head);
  if (problems) box.append(listOf(rows.filter(row => row.status !== "ok")));
  if (fine.length) box.append(rest);
  return box;
}
const openHealth = new Set();
function healthRow(row) {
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
      : warnings ? ("No failures, " + warnings + " warning" + (warnings === 1 ? "" : "s")) : "All green";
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
const botsList = document.getElementById("bots");
if (botsList && typeof ResizeObserver !== "undefined") {
  new ResizeObserver(() => packBots(botsList)).observe(botsList);
}
health();
setInterval(health, 60000);
