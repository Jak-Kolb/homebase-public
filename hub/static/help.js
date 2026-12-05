/* Help page: load and copy the cloud-agent setup prompt. Never requests or displays a token. */
(function () {
  const handle = document.getElementById("cloudHandle");
  const promptBox = document.getElementById("cloudPrompt");
  const urlEl = document.getElementById("cloudBoardUrl");
  const status = document.getElementById("cloudCopyStatus");
  const copyBtn = document.getElementById("copyCloudPrompt");
  if (!handle || !promptBox || !copyBtn) return;

  let timer = 0;

  function showStatus(msg, ok) {
    status.textContent = msg || "";
    status.className = "status" + (msg ? (ok ? " good" : " bad") : "");
  }

  async function load() {
    const q = handle.value.trim();
    const path = "/api/help/cloud-agent-prompt" + (q ? "?handle=" + encodeURIComponent(q) : "");
    try {
      const resp = await fetch(path, { credentials: "same-origin" });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok) throw new Error(data.error || "Could not load the prompt");
      promptBox.value = data.prompt || "";
      if (urlEl) urlEl.textContent = data.board_url || "/board";
    } catch (err) {
      showStatus(err.message, false);
    }
  }

  handle.addEventListener("input", function () {
    clearTimeout(timer);
    timer = setTimeout(load, 200);
  });

  copyBtn.addEventListener("click", async function () {
    const text = promptBox.value;
    if (!text) {
      showStatus("The prompt is not ready yet.", false);
      return;
    }
    try {
      await navigator.clipboard.writeText(text);
      showStatus("Copied.", true);
    } catch (err) {
      promptBox.select();
      showStatus("Select the prompt and copy it.", false);
    }
  });

  load();
})();
