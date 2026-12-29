/* Access page (admin only): per-account area toggles and invite links. The columns come from the
   hub's tab registry (/api/access), so a new tab, a plugin's included, appears here by itself. */
(function () {
  const head = document.getElementById("accessHead");
  const body = document.getElementById("accessBody");
  const errorBox = document.getElementById("accessError");
  const inviteAreas = document.getElementById("inviteAreas");
  const inviteList = document.getElementById("inviteList");

  function showError(msg) {
    errorBox.textContent = msg;
    errorBox.hidden = !msg;
  }

  async function api(path, method, payload) {
    const resp = await fetch(path, {
      method: method || "GET",
      headers: payload ? { "Content-Type": "application/json" } : {},
      body: payload ? JSON.stringify(payload) : undefined,
      credentials: "same-origin",
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || "Request failed (" + resp.status + ")");
    return data;
  }

  function cell(text) {
    const td = document.createElement("td");
    td.textContent = text;
    return td;
  }

  function el(tag, props, children) {
    const node = Object.assign(document.createElement(tag), props || {});
    (children || []).forEach((c) => node.append(c));
    return node;
  }

  const accessPath = (name) => "/api/access/" + encodeURIComponent(name);

  /* One switch: an area on or off for an account. */
  function toggle(user, area) {
    const box = el("input", { type: "checkbox", checked: user.access.includes(area.id) });
    box.setAttribute("aria-label", area.label + " for " + user.username);
    box.addEventListener("change", async () => {
      try {
        showError("");
        await api(accessPath(user.username), "PATCH", { area: area.id, allowed: box.checked });
        if (area.id === "ai_apps") load(); // what was off from before is gone now
      } catch (err) {
        box.checked = !box.checked;
        showError(err.message);
      }
    });
    return el("td", {}, [box]);
  }

  /* The apps each account has connected, and signing one out. */
  function renderApps(data) {
    const section = document.getElementById("appsSection");
    const box = document.getElementById("appsUsers");
    const users = data.users.filter((u) => {
      const have = data.mcp && data.mcp.tokens[u.username];
      return have && have.oauth.length + have.api.length;
    });
    section.hidden = !users.length;
    box.replaceChildren();
    const day = (iso) => new Date(iso).toLocaleDateString([], { month: "short", day: "numeric" });
    users.forEach((u) => {
      const list = el("ul", { className: "plain apps-list" });
      const item = (text, verb, payload) => {
        const b = el("button", { type: "button", className: "secondary", textContent: verb });
        b.addEventListener("click", async () => {
          try {
            showError("");
            await api(accessPath(u.username) + "/mcp-revoke", "POST", payload);
            load();
          } catch (err) {
            showError(err.message);
          }
        });
        list.append(el("li", {}, [el("span", { textContent: text }), b]));
      };
      const tokens = data.mcp.tokens[u.username];
      tokens.oauth.forEach((c) => item(c.name + ", connected " + day(c.created_at), "Sign out", { kind: "oauth", client_id: c.client_id }));
      tokens.api.forEach((t) => item(t.name + ", " + (t.last_used_at ? "last used " + day(t.last_used_at) : "never used"), "Remove", { kind: "token", name: t.name }));
      box.append(el("h3", { textContent: u.username }), list);
    });
  }

  function render(data) {
    const named = (list) => list.map((a) => a.label).join(", ").replace(/, ([^,]*)$/, " and $1");
    const locked = data.areas.filter((a) => !a.grantable);
    document.getElementById("accessLede").textContent = "New accounts and new pages start closed." +
      (locked.length ? (data.home ? " Only you can open " : " Not yours to give: ") + named(locked) + "." : "");
    const areas = data.areas.filter((a) => a.grantable);
    const isAi = (a) => data.ai.includes(a.id);
    const pages = areas.filter((a) => !isAi(a)), ai = areas.filter(isAi);
    document.getElementById("accessGroups").replaceChildren(
      el("td"), el("th", { textContent: "Can open", colSpan: pages.length, scope: "colgroup" }),
      el("th", { textContent: "AI apps and bots", colSpan: ai.length, scope: "colgroup", className: "ai-first" }));
    head.replaceChildren(el("th", { textContent: "Account", scope: "col" }));
    [...pages, ...ai].forEach((a) => {
      head.append(el("th", { textContent: a.label, title: a.description, scope: "col", className: a === ai[0] ? "ai-first" : "" }));
    });
    body.replaceChildren();
    data.users.forEach((u) => {
      const tr = el("tr", {}, [cell(u.username)]);
      if (u.is_admin) {
        // Another admin opens every page, but the owner's computer and model are the owner's to share.
        const given = data.home && !u.is_home ? ai.filter((a) => data.owner_gives.includes(a.id)) : [];
        const all = cell("Admin: opens everything");
        all.colSpan = areas.length - given.length;
        all.className = "muted";
        tr.append(all, ...given.map((a) => toggle(u, a)));
      } else {
        pages.forEach((a) => tr.append(toggle(u, a)));
        ai.forEach((a) => {
          const td = toggle(u, a);
          if (a === ai[0]) td.className = "ai-first";
          const off = a.id === "ai_apps" && data.mcp && data.mcp.withheld[u.username];
          if (off) td.append(el("span", { className: "muted", textContent: " Still off from before: " + off.join(", ") + ". Turn this off and on again to give everything." }));
          tr.append(td);
        });
      }
      body.append(tr);
    });
    const notes = document.getElementById("aiNotes");
    notes.replaceChildren(...ai.map((a) => el("li", {}, [el("strong", { textContent: a.label }), ": " + a.description + "."])));
    inviteAreas.replaceChildren();
    areas.forEach((a) => {
      const label = document.createElement("label");
      const box = Object.assign(document.createElement("input"), { type: "checkbox", value: a.id, checked: a.id === "ai_apps" });
      label.append(box, " " + a.label);
      label.title = a.description;
      inviteAreas.appendChild(label);
    });
    inviteList.replaceChildren();
    data.invites.forEach((i) => {
      const li = document.createElement("li");
      const day = (iso) => new Date(iso).toLocaleDateString([], { month: "short", day: "numeric" });
      const names = String(i.access || "").split(/[ ,]+/).filter(Boolean).map((id) => (data.areas.find((a) => a.id === id) || { label: id }).label);
      li.textContent = names.join(", ") || "Nothing yet";
      li.title = "Made " + day(i.created_at);
      li.append(Object.assign(document.createElement("span"), { className: "muted",
        textContent: i.used_at ? "Used by " + (i.used_by || "?") : "Open until " + day(i.expires_at) }));
      inviteList.appendChild(li);
    });
    renderApps(data);
  }

  async function load() {
    try {
      render(await api("/api/access"));
    } catch (err) {
      showError(err.message);
    }
  }

  document.getElementById("inviteForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const access = Array.from(inviteAreas.querySelectorAll("input:checked")).map((b) => b.value);
    try {
      showError("");
      const data = await api("/api/invites", "POST", { access });
      document.getElementById("inviteUrl").textContent = data.url;
      document.getElementById("inviteResult").hidden = false;
      load();
    } catch (err) {
      showError(err.message);
    }
  });

  load();
})();
