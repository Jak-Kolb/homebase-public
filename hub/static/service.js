/* "Keep running in the background" in the owner's Settings menu: the same code as
   `homebase service on|off`. Loads its state the first time the menu opens; only the hub's
   owner sees it (anyone else gets 403 and the switch stays hidden). */
(function () {
  var pick, toggle, note, lingerBtn, loaded = false, shown = {};

  function say(text) { note.textContent = text || ""; }

  function api(method, url, body) {
    return fetch(url, {
      method: method,
      credentials: "same-origin",
      headers: body ? { "Content-Type": "application/json", Accept: "application/json" } : { Accept: "application/json" },
      body: body ? JSON.stringify(body) : undefined
    }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok) throw new Error(data.error || "Couldn't reach homebase (" + resp.status + ").");
        return data;
      });
    });
  }

  function show(status) {
    shown = status;
    pick.hidden = false;
    toggle.checked = Boolean(status.on);
    toggle.disabled = !status.supported;
    toggle.parentNode.hidden = !status.supported; // can't be managed from here: only say why
    lingerBtn.hidden = !(status.on && status.linger === false);
    if (!status.supported) say(status.reason);
    else if (!status.on) say(status.active ? "Off: homebase is running now, but won't start by itself." :
      "Off: homebase stops when you close the terminal it runs in.");
    else if (!status.active) say("On, but not running yet.");
    else say(status.managed === "other" ? "On: starts at login. This service was set up outside homebase." :
      "On: starts at login and restarts if it stops.");
  }

  function load() {
    if (loaded) return;
    loaded = true;
    api("GET", "/api/service").then(show).catch(function () { pick.hidden = true; });
  }

  function waitForService(tries) {
    fetch("/health", { cache: "no-store" }).then(function (resp) {
      if (resp.ok && tries < 28) { location.reload(); return; }
      throw new Error("not yet");
    }).catch(function () {
      if (tries <= 0) { say("The service didn't answer yet. Check with: homebase service status"); return; }
      setTimeout(function () { waitForService(tries - 1); }, 1000);
    });
  }

  function change() {
    var on = toggle.checked;
    if (!on && !window.confirm(shown.managed === "other" ?
      "Stop homebase?\n\nhomebase stops now on every device, and bots lose their connection. It won't start at " +
      "login. Its setup stays in place.\n\nTo start it again, run on this computer:\n\n  " + shown.start_command :
      "Turn off background running?\n\nIf homebase is running as the background service, it stops now and this " +
      "page stops working. To start it again, run in a terminal:\n\n  homebase service on\n\nor start it by hand " +
      "with ./setup or `uv run homebase` in the hub folder.")) {
      toggle.checked = true;
      return;
    }
    toggle.disabled = true;
    say(on ? "Turning on…" : "Turning off…");
    api("POST", "/api/service", { on: on }).then(function (status) {
      if (status.handover) {
        say("Handing over to the background service. You can close the terminal homebase was running in; " +
            "this page reloads when the service answers.");
        setTimeout(function () { waitForService(30); }, 2500);
        return;
      }
      if (status.stopping) {
        say("Off. homebase is stopping. Start it again with: " +
          (status.managed === "other" ? status.start_command : status.start_by_hand));
        return;
      }
      show(status);
    }).catch(function (err) {
      toggle.checked = !on;
      toggle.disabled = false;
      say(err.message);
    });
  }

  function linger() {
    lingerBtn.disabled = true;
    api("POST", "/api/service/linger").then(function (res) {
      lingerBtn.hidden = res.ok;
      lingerBtn.disabled = false;
      say(res.ok ? "It keeps running while you're logged out." :
        "That needs an administrator on this machine. Run in a terminal: " + res.command);
    }).catch(function (err) { lingerBtn.disabled = false; say(err.message); });
  }

  function init() {
    pick = document.getElementById("servicePick");
    toggle = document.getElementById("serviceToggle");
    note = document.getElementById("serviceNote");
    lingerBtn = document.getElementById("serviceLinger");
    var btn = document.getElementById("settingsBtn");
    if (!pick || !toggle || !note || !lingerBtn || !btn) return;
    btn.addEventListener("click", load);
    toggle.addEventListener("change", change);
    lingerBtn.addEventListener("click", linger);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
