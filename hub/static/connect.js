/* Connect AI apps: the signed-in account's own logins at outside services. */
(function () {
  const $ = (id) => document.getElementById(id);

  async function api(path, method, payload) {
    $("connectError").hidden = true;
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

  function render(data) {
    const day = (iso) => new Date(iso).toLocaleDateString([], { month: "short", day: "numeric" });
    $("appNone").hidden = data.apps.length > 0;
    $("appList").replaceChildren(...data.apps.map((a) => {
      const li = document.createElement("li");
      const name = Object.assign(document.createElement("strong"), { textContent: a.name });
      const since = Object.assign(document.createElement("span"), { className: "muted", textContent: (a.app ? a.app + ", " : "") + "connected " + day(a.since) });
      const out = Object.assign(document.createElement("button"), { type: "button", className: "secondary", textContent: "Sign out" });
      out.setAttribute("aria-label", "Sign out " + a.name);
      out.addEventListener("click", () => run(out, "/api/connect/apps/sign-out", "POST", { kind: a.kind, id: a.id }));
      li.append(name, since, out);
      return li;
    }));
    $("claudeSteps").hidden = !data.address;
    $("claudeOff").hidden = !!data.address;
    $("claudeAddress").textContent = data.address || "";
    const off = data.enabled === false;
    $("claudeOff").textContent = off ? "Connect AI apps is off for your account. You can still sign out your bots and disconnect GitHub."
      : data.admin ? "An admin account can't connect Claude here. Use an ordinary account for it."
      : "This hub isn't set up for Claude to connect yet. Ask its owner.";
    const github = data.services.github;
    $("githubOn").hidden = !github;
    $("githubForm").hidden = off || !!github;
    $("githubLogin").textContent = github ? github.login : "";
  }

  async function run(button, path, method, payload) {
    if (button) button.disabled = true;
    try {
      render(await api(path, method, payload));
    } catch (err) {
      $("connectError").textContent = err.message;
      $("connectError").hidden = false;
    } finally {
      if (button) button.disabled = false;
    }
  }

  $("githubForm").addEventListener("submit", async (event) => {
    event.preventDefault();
    const token = $("githubToken").value;
    $("githubToken").value = "";
    await run(event.submitter, "/api/connect/github", "POST", { token });
  });
  $("githubOff").addEventListener("click", () => run($("githubOff"), "/api/connect/github", "DELETE"));
  $("claudeCopy").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("claudeAddress").textContent);
      $("claudeCopy").textContent = "Copied";
    } catch (err) {
      getSelection().selectAllChildren($("claudeAddress")); // no clipboard here: leave it selected to copy
    }
  });
  run(null, "/api/connect");
})();
