/* Namespaces localStorage per (user, tool) and syncs it to the hub.
   This classic script is injected at the top of <head> so it runs before
   the tool's module scripts. The server also seeds window.__STUDY_HUB_STORE__. */
(function () {
  const script = document.currentScript;
  const toolId = script && script.getAttribute("data-tool-id");
  const userId = script && script.getAttribute("data-user-id");
  if (!toolId || !userId) return;

  const prefix = "sh:" + userId + ":" + toolId + ":";
  const original = window.localStorage;
  let seed = {};
  const seedEl = document.getElementById("study-hub-store");
  if (seedEl) {
    try { seed = JSON.parse(seedEl.textContent || "{}"); } catch (_) { seed = {}; }
  }


  try {
    for (const key of Object.keys(seed)) {
      original.setItem(prefix + key, seed[key]);
    }
  } catch (_) {
    /* private mode or quota: the in-memory wrapper below still works for the tab */
  }

  function namespacedKeys() {
    const keys = [];
    for (let i = 0; i < original.length; i++) {
      const full = original.key(i);
      if (full && full.indexOf(prefix) === 0) keys.push(full);
    }
    return keys;
  }

  function snapshot() {
    const keys = {};
    for (const full of namespacedKeys()) {
      keys[full.slice(prefix.length)] = original.getItem(full);
    }
    return keys;
  }

  let timer = null;
  function scheduleSync() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(push, 300);
  }

  function push() {
    fetch("/api/tools/" + encodeURIComponent(toolId) + "/store", {
      method: "PUT",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ keys: snapshot() }),
    }).catch(function () {});
  }

  const wrapper = {
    getItem(key) {
      return original.getItem(prefix + String(key));
    },
    setItem(key, value) {
      original.setItem(prefix + String(key), String(value));
      scheduleSync();
    },
    removeItem(key) {
      original.removeItem(prefix + String(key));
      scheduleSync();
    },
    clear() {
      for (const full of namespacedKeys()) original.removeItem(full);
      scheduleSync();
    },
    key(index) {
      const keys = namespacedKeys().map(function (full) { return full.slice(prefix.length); });
      return keys[index] == null ? null : keys[index];
    },
    get length() {
      return namespacedKeys().length;
    },
  };

  try {
    Object.defineProperty(window, "localStorage", {
      configurable: true,
      enumerable: true,
      get: function () { return wrapper; },
    });
  } catch (_) {
    try {
      window.localStorage.getItem = wrapper.getItem;
      window.localStorage.setItem = wrapper.setItem;
      window.localStorage.removeItem = wrapper.removeItem;
      window.localStorage.clear = wrapper.clear;
    } catch (__) { /* give up; isolation will still hold via different browsers */ }
  }

  window.addEventListener("pagehide", push);
  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "hidden") push();
  });

  const link = document.createElement("a");
  link.href = "/";
  link.textContent = "← Study Hub";
  link.style.cssText = "position:fixed;right:12px;bottom:12px;z-index:2147483646;background:#1a1f27;color:#8ab4ff;padding:6px 10px;border-radius:999px;font:600 13px system-ui,sans-serif;text-decoration:none;border:1px solid #2a313c;box-shadow:0 2px 8px rgba(0,0,0,.35)";
  function attach() {
    if (document.body) document.body.appendChild(link);
    else document.addEventListener("DOMContentLoaded", attach);
  }
  attach();
})();
