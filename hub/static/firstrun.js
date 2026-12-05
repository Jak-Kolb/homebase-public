/* Owner onboarding actions on the home and Help pages. */
(function () {
  function bind(buttonId, statusId, endpoint, next, errorMessage) {
    const button = document.getElementById(buttonId);
    const status = document.getElementById(statusId);
    button?.addEventListener("click", async () => {
      button.disabled = true;
      status.textContent = "";
      try {
        const resp = await fetch(endpoint, {
          method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: "{}"
        });
        if (resp.ok) {
          location.assign(next);
          return;
        }
        const result = await resp.json();
        status.textContent = result.error || errorMessage;
      } catch {
        status.textContent = errorMessage;
      }
      button.disabled = false;
    });
  }

  bind("addSamples", "sampleMaterialsStatus", "/api/notes/samples", "/notes", "Could not add sample materials.");
  bind("addExampleQuiz", "exampleQuizStatus", "/api/tools/example-quiz", "/", "Could not install the example quiz.");
  bind("dismissFirstRun", "exampleQuizStatus", "/api/tools/example-quiz/dismiss", "/", "Could not save your dismissal.");
})();
