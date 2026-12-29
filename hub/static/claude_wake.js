/* Access page: waking claude-ai through its scheduled task (claude_wake.py). Only the setup owner gets an answer from
   /api/claude-wake; for anyone else the section stays hidden. */
(function () {
  const $ = (id) => document.getElementById(id);
  let csrf = "";

  function show(data) {
    csrf = data.csrf;
    $("wakeClaude").hidden = false;
    $("wakeOn").checked = data.enabled;
    $("wakeOn").disabled = !data.saved && !data.enabled;
    $("wakeMost").value = data.per_hour;
    $("wakeMost").max = data.most_per_hour;
    $("wakeSetup").hidden = data.saved || Boolean(data.problem);
    error(data.problem);
    $("wakeResult").textContent = data.result
      ? "Last result, " + new Date(data.result_at).toLocaleString() + ": " + data.result
      : "No wakes yet.";
  }

  function error(text) {
    $("wakeError").textContent = text || "";
    $("wakeError").hidden = !text;
  }

  async function load() {
    const resp = await fetch("/api/claude-wake", { credentials: "same-origin" });
    if (resp.ok) show(await resp.json());
  }

  $("wakeForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const resp = await fetch("/api/claude-wake", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Bot-CSRF": csrf },
      body: JSON.stringify({ enabled: $("wakeOn").checked, per_hour: Number($("wakeMost").value) }),
    }).catch(() => null);
    const data = resp ? await resp.json().catch(() => ({})) : {};
    if (resp && resp.ok) show(data);
    else error(data.error || "That wasn't saved. Refresh the page and try again.");
  });

  load();
})();
