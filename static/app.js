const StudyHub = {
  loginPage() {
    const form = document.getElementById("form");
    const error = document.getElementById("error");
    const signupBtn = document.getElementById("signupBtn");
    if (!form) return;

    const next = new URLSearchParams(location.search).get("next") || "/";
    let mode = "login";
    signupBtn?.addEventListener("click", (event) => {
      mode = "signup";
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const data = new FormData(form);
      const payload = {
        username: String(data.get("username") || ""),
        pin: String(data.get("pin") || ""),
      };
      const path = mode === "signup" ? "/api/signup" : "/api/login";
      error.hidden = true;
      error.textContent = "";
      try {
        const response = await fetch(path, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) {
          error.textContent = body.error || "Could not sign in.";
          error.hidden = false;
          return;
        }
        location.assign(next.startsWith("/") && !next.startsWith("//") ? next : "/");
      } catch (err) {
        error.textContent = "Network error. Try again.";
        error.hidden = false;
      } finally {
        mode = "login";
      }
    });
  },
};

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", () => StudyHub.loginPage());
} else {
  StudyHub.loginPage();
}

