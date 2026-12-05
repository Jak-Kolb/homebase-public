/* Colour scheme for the hub's own pages (home, Materials, Board, Approvals) and the
   Settings menu in their header. Loaded in <head> so the saved scheme is set before
   the first paint. Hosted tools do not load this file. */
(function () {
  var KEY = "homebase.theme";
  var THEMES = [["midnight", "Midnight"], ["light", "Light"], ["forest", "Forest"], ["ember", "Ember"]];
  var root = document.documentElement;

  function saved() {
    var id = null;
    try { id = localStorage.getItem(KEY); } catch (_) {}
    return THEMES.some(function (t) { return t[0] === id; }) ? id : "midnight";
  }
  function apply(id) {
    if (id === "midnight") root.removeAttribute("data-theme");
    else root.setAttribute("data-theme", id);
  }
  apply(saved());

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
        try { localStorage.setItem(KEY, t[0]); } catch (_) {}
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
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initMenu);
  else initMenu();
})();
