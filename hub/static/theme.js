/* The hub's own pages (home, Materials, Board, Approvals...): colour scheme, side menu and
   Settings. Loaded in <head> so the scheme and the menu's shape are set before the first
   paint. Hosted tools do not load this file. */
(function () {
  var KEY = "homebase.theme";
  var THEMES = [["midnight", "Midnight"], ["light", "Light"], ["forest", "Forest"], ["ember", "Ember"]];
  var root = document.documentElement;
  // Kept from the start: a page may give its own scripts another storage for each account (Games does).
  var store = null;
  try { store = window.localStorage; } catch (_) {}

  function saved() {
    var id = null;
    try { id = store.getItem(KEY); } catch (_) {}
    return THEMES.some(function (t) { return t[0] === id; }) ? id : "midnight";
  }
  function apply(id) {
    if (id === "midnight") root.removeAttribute("data-theme");
    else root.setAttribute("data-theme", id);
  }
  apply(saved());

  // The menu stands beside the page (html.rail) while the page itself has 1200px, counting only what
  // an open Ask panel leaves. Otherwise, and around an open PDF, it is a bar with a Menu button.
  var RAIL_MIN = 1200;
  function fitShell() {
    var room = window.innerWidth;
    if (room > 720 && root.classList.contains("sh-chat-docked")) {
      room -= parseFloat(getComputedStyle(root).getPropertyValue("--sh-chat-width")) || 0;
    }
    var pdf = document.body && document.body.classList.contains("pdf-open");
    root.classList.toggle("rail", !pdf && room >= RAIL_MIN);
  }
  fitShell();
  window.addEventListener("resize", fitShell);

  // Mark the menu entry of the page you are on. The Board page calls this again when it switches to Bot talk.
  function markHere(path, search) {
    var bots = /[?&]tab=bots\b/.test(search);
    var best = null;
    document.querySelectorAll("#hubNav a").forEach(function (a) {
      a.removeAttribute("aria-current");
      var url = new URL(a.href, location.href);
      var base = url.pathname.replace(/\/$/, "");
      var on = base ? path === base || path.indexOf(base + "/") === 0 : path === "/" || path.indexOf("/t/") === 0;
      if (on && base === "/board" && /tab=bots/.test(url.search) !== bots) on = false;
      if (on) best = a;
    });
    if (best) best.setAttribute("aria-current", "page");
    var name = document.getElementById("hereName");
    if (name) name.textContent = best ? best.textContent : "";
  }
  window.HomebaseShell = { markHere: markHere };

  function initShell() {
    var btn = document.getElementById("menuBtn");
    var nav = document.getElementById("hubNav");
    if (!btn || !nav) return;
    markHere(location.pathname, location.search);
    fitShell();
    var watch = new MutationObserver(fitShell);
    watch.observe(root, { attributes: true, attributeFilter: ["class", "style"] });
    watch.observe(document.body, { attributes: true, attributeFilter: ["class"] });
    function setOpen(open) {
      nav.classList.toggle("open", open);
      btn.setAttribute("aria-expanded", String(open));
    }
    btn.addEventListener("click", function () { setOpen(!nav.classList.contains("open")); });
    document.addEventListener("click", function (event) {
      if (!nav.contains(event.target) && !btn.contains(event.target)) setOpen(false);
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && nav.classList.contains("open")) {
        setOpen(false);
        btn.focus();
      }
    });
    // Focus the page without touching the address: Materials reads its view from the hash.
    document.querySelector(".skip-link").addEventListener("click", function (event) {
      event.preventDefault();
      var main = Array.prototype.find.call(document.querySelectorAll("main"), function (m) { return m.offsetParent; });
      if (!main) return;
      main.setAttribute("tabindex", "-1");
      main.focus();
    });
  }

  function initMenu() {
    var btn = document.getElementById("settingsBtn");
    var menu = document.getElementById("settingsMenu");
    var pick = document.getElementById("themePick");
    if (!btn || !menu || !pick) return;
    var current = saved();
    THEMES.forEach(function (t) {
      var label = document.createElement("label");
      var input = document.createElement("input");
      input.type = "radio";
      input.name = "theme";
      input.value = t[0];
      input.checked = t[0] === current;
      input.addEventListener("change", function () {
        apply(t[0]);
        try { store.setItem(KEY, t[0]); } catch (_) {}
      });
      label.append(input, " " + t[1]);
      pick.appendChild(label);
    });

    function setOpen(open) {
      menu.hidden = !open;
      btn.setAttribute("aria-expanded", String(open));
    }
    btn.addEventListener("click", function () {
      setOpen(menu.hidden);
      if (!menu.hidden) pick.querySelector("input:checked").focus();
    });
    document.addEventListener("click", function (event) {
      if (!menu.hidden && !menu.contains(event.target) && !btn.contains(event.target)) setOpen(false);
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && !menu.hidden) {
        setOpen(false);
        btn.focus();
      }
    });
    // fetch keeps the menu on the page without a reload. (The plain form POST also works: the
    // Referrer-Policy is same-origin, so the browser sends the real Origin, not "null".)
    menu.querySelector("form[action='/logout']").addEventListener("submit", function (event) {
      event.preventDefault();
      fetch("/api/logout", { method: "POST", credentials: "same-origin", headers: { Accept: "application/json" } })
        .finally(function () { location.assign("/login"); });
    });
    menu.addEventListener("focusout", function (event) {
      if (event.relatedTarget && !menu.contains(event.relatedTarget) && event.relatedTarget !== btn) setOpen(false);
    });
  }
  // "More" menus (details.more): one open at a time, closed by Escape, a click elsewhere or a choice.
  function initMore() {
    function closeAll(but) {
      document.querySelectorAll("details.more[open]").forEach(function (d) { if (d !== but) d.open = false; });
    }
    document.addEventListener("click", function (event) {
      var own = event.target.closest(".more");
      closeAll(own && !event.target.closest(".more-menu button") ? own : null);
    });
    document.addEventListener("keydown", function (event) {
      var open = event.key === "Escape" && document.querySelector("details.more[open]");
      if (open) { open.open = false; open.querySelector("summary").focus(); }
    });
  }
  function init() { initShell(); initMenu(); initMore(); }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
