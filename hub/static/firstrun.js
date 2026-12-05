/* First-run card on the home page (admin): dismiss it or load the bundled examples. */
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
  const quiz = document.getElementById("addExampleQuiz");
  const quizStatus = document.getElementById("exampleQuizStatus");
  quiz?.addEventListener("click", async () => {
    quiz.disabled = true;
    quizStatus.textContent = "";
    try {
      const resp = await fetch("/api/tools/example-quiz", {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: "{}"
      });
      if (resp.ok) {
        location.assign("/");
        return;
      }
      const result = await resp.json();
      quizStatus.textContent = result.error || "Could not install the example quiz.";
    } catch {
      quizStatus.textContent = "Could not install the example quiz.";
    }
    quiz.disabled = false;
  });
})();
