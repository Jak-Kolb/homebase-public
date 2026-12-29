/* Bot roles on the Bots page: a menu on each bot's card, and the Roles card where the owner ranks each role's bots.
   bots.js draws the cards and calls these. */
"use strict";
const botRoles = {roles: [], bots: []};
const rolesBox = document.getElementById("roles-list");

async function loadRoles() {
  const response = await fetch("/api/bots/roles");
  if (response.ok) Object.assign(botRoles, await response.json());
  drawRoles();
}

async function changeRole(body) {
  try {
    const response = await fetch("/api/bots/roles", {method: "POST",
      headers: {"Content-Type": "application/json", "X-Bot-CSRF": csrf}, body: JSON.stringify(body)});
    if (!response.ok) throw Error((await response.json().catch(() => ({}))).error || "The role wasn't saved.");
    Object.assign(botRoles, await response.json());
  } catch (error) {
    showError(error);
  }
  drawRoles();
}

function roleBot(name) {
  return botRoles.bots.find(b => b.bot === name) || {bot: name, handle: name};
}

// The menu on a bot's card. A bot may hold any number of roles.
function roleMenu(bot) {
  const known = botRoles.bots.find(b => b.bot === bot.handle || b.bot === bot.profile || b.handle === bot.handle);
  if (!known) return "";
  const box = document.createElement("details");
  box.className = "bt-roles";
  box.dataset.bot = known.bot;
  const list = document.createElement("div");
  list.className = "bt-role-ticks";
  for (const role of botRoles.roles) {
    const label = document.createElement("label");
    label.className = "bt-check";
    const tick = document.createElement("input");
    tick.type = "checkbox";
    tick.dataset.role = role.id;
    tick.onchange = () => changeRole({role: role.id, bot: known.bot, on: tick.checked});
    label.append(tick, " " + role.label);
    list.append(label);
  }
  box.append(document.createElement("summary"), list);
  syncMenu(box);
  return box;
}

function syncMenu(box) {
  const held = botRoles.roles.filter(r => r.bots.includes(box.dataset.bot));
  box.querySelector("summary").textContent = "Roles: " + (held.map(r => r.label).join(", ") || "none");
  for (const tick of box.querySelectorAll("input")) tick.checked = held.some(r => r.id === tick.dataset.role);
}

function drawRoles() {
  document.querySelectorAll(".bt-roles").forEach(syncMenu);
  const active = rolesBox.contains(document.activeElement) ? document.activeElement.dataset.key : "";
  rolesBox.replaceChildren(...botRoles.roles.map(role => {
    const group = document.createElement("section");
    group.className = "bt-role";
    const title = document.createElement("h3");
    title.textContent = role.label;
    const list = document.createElement("ol");
    role.bots.forEach((name, at) => {
      const bot = roleBot(name), row = document.createElement("li");
      const who = document.createElement("span");
      who.className = "bt-role-who";
      const handle = document.createElement("strong"), runs = document.createElement("span");
      handle.textContent = "@" + bot.handle;
      runs.className = "bt-hint";
      runs.textContent = bot.note || [bot.model, bot.effort].filter(Boolean).join(", ");
      who.append(handle, " ", runs);
      row.append(who);
      for (const [text, what, body, off] of [["↑", "Move up", {move: -1}, at === 0],
        ["↓", "Move down", {move: 1}, at === role.bots.length - 1], ["×", "Remove", {on: false}, false]]) {
        const button = smallButton(text, () => changeRole({role: role.id, bot: name, ...body}));
        button.setAttribute("aria-label", what + " @" + bot.handle + ", " + role.label);
        button.title = what;
        button.disabled = off;
        button.dataset.key = role.id + " " + name + " " + what;
        row.append(button);
      }
      list.append(row);
    });
    const left = botRoles.bots.filter(b => !role.bots.includes(b.bot));
    const add = document.createElement("select");
    add.setAttribute("aria-label", "Add a bot to " + role.label);
    add.dataset.key = role.id + " add";
    add.append(new Option(role.bots.length ? "Add a bot…" : "No bots yet. Add one…", ""), ...left.map(b => new Option("@" + b.handle, b.bot)));
    add.onchange = () => add.value && changeRole({role: role.id, bot: add.value, on: true});
    group.append(title, list);
    if (left.length) group.append(add);
    return group;
  }));
  const again = active && [...rolesBox.querySelectorAll("[data-key]")].find(el => el.dataset.key === active);
  if (again) again.focus();
}
