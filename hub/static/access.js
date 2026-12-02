/* Access page (admin only): per-account area toggles and invite links. */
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

  function render(data) {
    head.replaceChildren(Object.assign(document.createElement("th"), { textContent: "Account" }));
    data.areas.forEach((a) => {
      const th = document.createElement("th");
      th.textContent = a.id;
      th.title = a.label;
      head.appendChild(th);
    });
    body.replaceChildren();
    data.users.forEach((u) => {
      const tr = document.createElement("tr");
      tr.appendChild(cell(u.username + (u.is_admin ? " (admin)" : "")));
      data.areas.forEach((a) => {
        const td = document.createElement("td");
        const box = document.createElement("input");
        box.type = "checkbox";
        box.checked = u.is_admin || u.access.includes(a.id);
        box.disabled = u.is_admin;
        box.setAttribute("aria-label", a.id + " for " + u.username);
        box.addEventListener("change", async () => {
          try {
            showError("");
            await api("/api/access/" + encodeURIComponent(u.username), "PATCH", { area: a.id, allowed: box.checked });
          } catch (err) {
            box.checked = !box.checked;
            showError(err.message);
          }
        });
        td.appendChild(box);
        tr.appendChild(td);
      });
      body.appendChild(tr);
    });
    inviteAreas.replaceChildren();
    data.areas.forEach((a) => {
      const label = document.createElement("label");
      const box = Object.assign(document.createElement("input"), { type: "checkbox", value: a.id });
      label.append(box, " " + a.id);
      label.title = a.label;
      inviteAreas.appendChild(label);
    });
    inviteList.replaceChildren();
    data.invites.forEach((i) => {
      const li = document.createElement("li");
      const state = i.used_at ? "used by " + (i.used_by || "?") : "open until " + i.expires_at;
      li.textContent = i.created_at + " — " + (i.access || "nothing") + " — " + state;
      inviteList.appendChild(li);
    });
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
