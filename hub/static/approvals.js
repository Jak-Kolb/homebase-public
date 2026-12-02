// Approvals (admin only): what is waiting comes first; existing approvals open from the footer.
(function () {
  "use strict";
  var statusEl = document.getElementById("status");
  var KIND_LABEL = { "as-agent": "as agent", "deploy-hub": "deploy", "data-write": "data", "git-file": "git" };

  // ---------------------------------------------------------------- helpers
  async function api(path, opts) {
    var res = await fetch(path, Object.assign({ credentials: "same-origin" }, opts || {}));
    var body = await res.json().catch(function () { return {}; });
    if (res.status === 401) { location.href = "/login?next=/approvals"; throw new Error("Signed out"); }
    if (!res.ok) throw new Error(body.error || "Request failed (HTTP " + res.status + ")");
    return body;
  }
  function send(method, path, body) {
    return api(path, { method: method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  }
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  }
  function add(parent) {
    for (var i = 1; i < arguments.length; i++) if (arguments[i]) parent.appendChild(arguments[i]);
    return parent;
  }
  function button(label, cls, onClick) {
    var b = el("button", cls, label);
    b.type = "button";
    b.addEventListener("click", onClick);
    return b;
  }
  function ago(ms) {
    if (!ms) return "";
    var s = Math.round((Date.now() - ms) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400) return Math.round(s / 3600) + " h ago";
    return new Date(ms).toLocaleDateString();
  }
  function until(iso) {
    if (!iso) return "always";
    return "until " + new Date(iso).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  }
  function otp() {
    var input = el("input", "ap-otp");
    input.type = "text";
    input.inputMode = "numeric";
    input.autocomplete = "one-time-code";
    input.placeholder = "code";
    input.maxLength = 12;
    return input;
  }
  function kind(name) { return el("span", "ap-kind " + name, KIND_LABEL[name] || name); }
  function host(name) { return el("span", "ap-host", name); }
  async function act(fn) {
    statusEl.textContent = "";
    statusEl.className = "status";
    try { await fn(); } catch (err) { statusEl.textContent = err.message; statusEl.className = "status bad"; }
    load();
  }

  // ---------------------------------------------------------------- waiting
  function proposalCard(p) {
    var card = el("div", "ap-card");
    var title = el("span", "ap-title", p.agent + " proposes");
    add(card, add(el("div", "ap-card-head"), kind(p.kind), title, el("span", "ap-time", "#" + p.id + " · " + ago(p.created_at * 1000))));
    if ((p.flags || []).length) {
      var flags = el("div", "ap-flags");
      p.flags.forEach(function (f) { flags.appendChild(el("span", "ap-flag", f)); });
      card.appendChild(flags);
    }
    add(card, el("p", "ap-label", "What will run"), el("pre", "ap-code", p.review));
    if (p.reason) add(card, el("p", "ap-label", "Agent's note · not verified"), el("p", "ap-note", p.reason));
    var code = otp();
    var approve = button("Approve and run", null, function () {
      if (!code.value.trim()) { code.focus(); statusEl.textContent = "Enter the code from your authenticator app."; return; }
      approve.disabled = true;
      approve.textContent = "Running…";
      act(async function () {
        var r = await send("POST", "/api/proposals/" + p.id, { decision: "approve", fingerprint: p.fingerprint, code: code.value.trim() });
        statusEl.textContent = "#" + p.id + " " + r.proposal.status + " (exit " + r.proposal.result.exit + ").";
        statusEl.className = r.proposal.status === "done" ? "status good" : "status bad";
      });
    });
    var deny = button("Deny", "ghost danger ap-push", function () {
      act(function () { return send("POST", "/api/proposals/" + p.id, { decision: "deny", note: "" }); });
    });
    add(card, add(el("div", "ap-actions"), code, approve, deny));
    return card;
  }

  function siteCard(a) {
    var card = el("div", "ap-card");
    if (a.kind === "oauth") {
      add(card, add(el("div", "ap-card-head"), kind("sign-in"),
        add(el("span", "ap-title"), document.createTextNode(a.subject + " wants to connect as claude-ai")),
        el("span", "ap-time", "#" + a.id + " · " + ago(Date.parse(a.last_asked_at)))));
      card.appendChild(el("p", "ap-meta", "Approve only if you clicked Connect in Claude yourself just now."));
      add(card, add(el("div", "ap-actions"),
        button("Approve", null, function () { act(function () { return send("POST", "/api/approvals/" + a.id, { decision: "approve" }); }); }),
        button("Deny", "ghost danger ap-push", function () { act(function () { return send("POST", "/api/approvals/" + a.id, { decision: "deny" }); }); })));
      return card;
    }
    add(card, add(el("div", "ap-card-head"), kind("download"),
      add(el("span", "ap-title"), document.createTextNode(a.requester + " → "), host(a.subject)),
      el("span", "ap-time", "#" + a.id + " · " + ago(Date.parse(a.last_asked_at)))));
    card.appendChild(el("p", "ap-meta", "Hit the size limit for unknown sites (a large download or upload)" +
      (a.asks > 1 ? " · asked " + a.asks + "×" : "") + ". Approving lifts the limit for this site."));
    var everyone = el("input");
    everyone.type = "checkbox";
    var seg = el("div", "ap-seg");
    [["hour", "1 hour"], ["day", "1 day"], ["always", "Always"]].forEach(function (d) {
      seg.appendChild(button(d[1], null, function () {
        act(function () { return send("POST", "/api/approvals/" + a.id, { decision: "approve", duration: d[0], everyone: everyone.checked }); });
      }));
    });
    add(card, add(el("div", "ap-actions"), seg,
      add(el("label", "ap-check"), everyone, document.createTextNode("all agents")),
      button("Deny", "ghost danger ap-push", function () {
        act(function () { return send("POST", "/api/approvals/" + a.id, { decision: "deny" }); });
      })));
    return card;
  }

  function renderWaiting(proposals, sites) {
    var box = document.getElementById("waiting");
    box.replaceChildren();
    proposals.forEach(function (p) { box.appendChild(proposalCard(p)); });
    sites.forEach(function (a) { box.appendChild(siteCard(a)); });
    if (!proposals.length && !sites.length) {
      add(box, add(el("div", "ap-empty"), add(el("div"), el("strong", null, "Nothing waiting"),
        document.createTextNode("New proposals, large downloads and sign-ins will show up here."))));
    }
    document.title = (proposals.length + sites.length ? "(" + (proposals.length + sites.length) + ") " : "") + "Study Hub — Approvals";
  }

  // ---------------------------------------------------------------- proposals on/off
  function renderSwitch(data) {
    var state = document.getElementById("state");
    var banner = document.getElementById("banner");
    var slot = document.getElementById("switchSlot");
    banner.replaceChildren();
    slot.replaceChildren();
    if (!data.available) {
      state.hidden = true;
      add(banner, add(el("div", "ap-banner"), el("p", null, data.error || "The approval service isn't running.")));
      return;
    }
    var off = (data.switches || []).filter(function (s) { return !s.enabled && s.scope.indexOf("auto:") !== 0; });
    var allOff = off.some(function (s) { return s.scope === "all"; });
    state.hidden = false;
    state.className = allOff ? "ap-state off" : "ap-state";
    state.textContent = allOff ? "Proposals off" : "Proposals on";
    if (allOff) {
      var code = otp();
      add(banner, add(el("div", "ap-banner"), el("p", null, "Proposals are off: agents can't propose anything."), code,
        button("Turn on", null, function () {
          act(function () { return send("POST", "/api/proposals/switch", { scope: "all", on: true, code: code.value.trim() }); });
        })));
    } else {
      slot.appendChild(button("Turn all proposals off", "ghost danger", function () {
        act(function () { return send("POST", "/api/proposals/switch", { scope: "all", on: false }); });
      }));
    }
    var partial = off.filter(function (s) { return s.scope !== "all"; });
    if (partial.length) {
      add(banner, add(el("div", "ap-banner"), el("p", null, "Some proposals are off: " + partial.map(function (s) {
        return s.scope + (s.why ? " (" + s.why + ")" : "");
      }).join(", ")), el("p", "ap-meta", "Turn one back on with: approve on SCOPE")));
    }
    if (!data.enrolled) {
      add(banner, add(el("div", "ap-banner"), el("p", null, "No authenticator set up yet. On homebox: sudo approverd enroll /etc/approverd.toml")));
    }
  }

  // ---------------------------------------------------------------- existing
  var toggle = document.getElementById("toggleExisting");
  var existing = document.getElementById("existing");
  toggle.addEventListener("click", function () {
    existing.hidden = !existing.hidden;
    toggle.setAttribute("aria-expanded", String(!existing.hidden));
    toggle.textContent = existing.hidden ? "Existing approvals" : "Hide existing approvals";
    if (!existing.hidden) existing.scrollIntoView({ behavior: "smooth", block: "start" });
  });

  function ruleRow(r) {
    var row = el("div", "ap-row");
    add(row, add(el("div", "ap-row-main"), host(r.host),
      el("p", "ap-meta", (r.agent === "*" ? "all agents" : r.agent) + " · " + until(r.until))));
    var duration = el("select");
    [["hour", "1 hour"], ["day", "1 day"], ["always", "Always"]].forEach(function (d) {
      var o = el("option", null, d[1]);
      o.value = d[0];
      o.selected = r.until ? d[0] === "day" : d[0] === "always";
      duration.appendChild(o);
    });
    var everyone = el("input");
    everyone.type = "checkbox";
    everyone.checked = r.agent === "*";
    add(row, add(el("div", "ap-row-tools"), duration,
      add(el("label", "ap-check"), everyone, document.createTextNode("all agents")),
      button("Save", "small", function () {
        act(function () { return send("PATCH", "/api/approvals/rules", { host: r.host, agent: r.agent, duration: duration.value, everyone: everyone.checked }); });
      }),
      button("Remove", "small ghost danger", function () {
        act(function () { return api("/api/approvals/rules?host=" + encodeURIComponent(r.host) + "&agent=" + encodeURIComponent(r.agent), { method: "DELETE" }); });
      })));
    return row;
  }

  function blockRow(b) {
    var row = el("div", "ap-row");
    add(row, add(el("div", "ap-row-main"), host(b.subject), el("p", "ap-meta", b.requester + " · denied " + ago(Date.parse(b.decided_at)))),
      add(el("div", "ap-row-tools"), button("Lift block", "small ghost", function () {
        act(function () { return api("/api/approvals/blocks/" + b.id, { method: "DELETE" }); });
      })));
    return row;
  }

  function pastRow(p) {
    var details = el("details", "ap-past");
    add(details, add(el("summary"), kind(p.kind), el("span", "ap-title", p.agent + " · #" + p.id),
      el("span", "ap-status " + p.status, p.status), el("span", "ap-time", ago((p.decided_at || p.created_at) * 1000))));
    var body = add(el("div", "ap-past-body"), el("p", "ap-label", "What ran"), el("pre", "ap-code", p.review));
    if (p.result) add(body, el("p", "ap-label", "Result · exit " + p.result.exit), el("pre", "ap-code", p.result.output || "(no output)"));
    if (p.note) body.appendChild(el("p", "ap-meta", "Note: " + p.note));
    details.appendChild(body);
    return details;
  }

  function fillList(id, countId, items, render, empty) {
    var box = document.getElementById(id);
    box.replaceChildren();
    document.getElementById(countId).textContent = items.length ? "(" + items.length + ")" : "";
    if (!items.length) box.appendChild(el("div", "ap-blank", empty));
    items.forEach(function (item) { box.appendChild(render(item)); });
  }

  // ---------------------------------------------------------------- load
  async function load() {
    try {
      var results = await Promise.all([api("/api/approvals?status=pending"), api("/api/proposals")]);
      var sites = results[0], props = results[1];
      var all = props.proposals || [];
      renderSwitch(props);
      renderWaiting(all.filter(function (p) { return p.status === "pending"; }), sites.approvals || []);
      fillList("rules", "rulesCount", sites.rules || [], ruleRow, "No approved sites yet.");
      fillList("blocks", "blocksCount", sites.blocks || [], blockRow, "Nothing blocked.");
      fillList("history", "historyCount", all.filter(function (p) { return p.status !== "pending"; }), pastRow, "No past proposals.");
    } catch (err) {
      statusEl.textContent = err.message;
      statusEl.className = "status bad";
    }
  }

  // Don't redraw (and wipe) a code being typed or a rule being edited.
  function busy() {
    var a = document.activeElement;
    if (a && (a.tagName === "SELECT" || a.tagName === "INPUT")) return true;
    return Array.prototype.some.call(document.querySelectorAll("input.ap-otp"), function (i) { return i.value; });
  }

  load();
  setInterval(function () { if (!document.hidden && !busy()) load(); }, 15000);
})();
