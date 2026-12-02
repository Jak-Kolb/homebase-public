/* First-run card on the home page (admin): hide for good, or load the sample materials. */
(function () {
  const card = document.getElementById("firstRun");
  if (!card) return;
  const KEY = "homebase:firstrun-hidden";
  if (localStorage.getItem(KEY) !== "1") card.hidden = false;
  document.getElementById("dismissFirstRun")?.addEventListener("click", () => {
    localStorage.setItem(KEY, "1");
    card.hidden = true;
  });
  const samples = document.getElementById("addSamples");
  samples?.addEventListener("click", async () => {
    samples.disabled = true;
    const resp = await fetch("/api/notes/samples", { method: "POST", credentials: "same-origin",
                                                      headers: { "Content-Type": "application/json" }, body: "{}" });
    if (resp.ok) location.assign("/notes");
    else samples.disabled = false;
  });
})();
