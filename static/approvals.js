// Approvals (admin only). "Waiting for you": pending proposals, large downloads and sign-ins.
// "Existing approvals": approved sites (edit or remove), current blocks (lift), past proposals.
(function () {
  "use strict";
  var statusEl = document.getElementById("status");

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
  function when(value) { return value ? new Date(value).toLocaleString() : ""; }
  function button(label, cls, onClick) {
    var b = el("button", cls, label);
    b.type = "button";
    b.addEventListener("click", onClick);
    return b;
  }
  function codeInput() {
    var input = el("input");
    input.type = "text";
    input.inputMode = "numeric";
    input.autocomplete = "one-time-code";
    input.placeholder = "6-digit code";
    input.size = 10;
    return input;
  }
  async function act(fn) {
    statusEl.textContent = "";
    try { await fn(); } catch (err) { statusEl.textContent = err.message; }
    load();
  }

  // ---------------------------------------------------------------- tabs
  var tabWaiting = document.getElementById("tabWaiting");
  var tabExisting = document.getElementById("tabExisting");
  function show(which) {
    document.getElementById("waiting").hidden = which !== "waiting";
    document.getElementById("existing").hidden = which !== "existing";
    tabWaiting.className = which === "waiting" ? "" : "secondary";
    tabExisting.className = which === "existing" ? "" : "secondary";
  }
  tabWaiting.addEventListener("click", function () { show("waiting"); });
  tabExisting.addEventListener("click", function () { show("existing"); });

  // ---------------------------------------------------------------- waiting: proposals
  function proposalBody(box, p) {
    (p.flags || []).forEach(function (f) { box.appendChild(el("p", "status", "⚠ " + f)); });
    box.appendChild(el("p", "fine", "What will run (built from the frozen proposal):"));
    box.appendChild(el("pre", null, p.review));
    if (p.reason) {
      box.appendChild(el("p", "fine", p.agent + "'s explanation (its claim, not checked):"));
      box.appendChild(el("pre", null, p.reason));
    }
  }

  function pendingProposal(p) {
    var box = el("div", "box");
    var head = el("p");
    head.appendChild(el("strong", null, "#" + p.id + " " + p.kind + " "));
    head.appendChild(document.createTextNode("from " + p.agent + " · proposed " + when(p.created_at * 1000) +
      " · expires " + when(p.expires_at * 1000)));
    box.appendChild(head);
    proposalBody(box, p);
    var row = el("div", "row");
    var code = codeInput();
    row.appendChild(code);
    row.appendChild(button("Approve and run", null, function (ev) {
      if (!code.value.trim()) { statusEl.textContent = "Enter the code from your authenticator app."; return; }
      ev.target.disabled = true;
      ev.target.textContent = "Running…";
      act(async function () {
        var r = await send("POST", "/api/proposals/" + p.id, { decision: "approve", fingerprint: p.fingerprint, code: code.value.trim() });
        statusEl.textContent = "#" + p.id + " " + r.proposal.status + " (exit " + r.proposal.result.exit + ").";
      });
    }));
    row.appendChild(button("Deny", "secondary", function () {
      act(function () { return send("POST", "/api/proposals/" + p.id, { decision: "deny", note: "" }); });
    }));
    box.appendChild(row);
    return box;
  }

  function switchBar(data) {
    var bar = document.getElementById("switches");
    bar.replaceChildren();
    if (!data.available) { bar.appendChild(el("p", "empty", data.error || "The approval service isn't running.")); return; }
    if (!data.enrolled) bar.appendChild(el("p", "status", "No authenticator enrolled yet: sudo approverd enroll /etc/approverd.toml"));
    var off = (data.switches || []).filter(function (s) { return !s.enabled && s.scope.indexOf("auto:") !== 0; });
    var allOff = off.some(function (s) { return s.scope === "all"; });
    var row = el("div", "row");
    row.appendChild(el("span", null, allOff ? "Proposals are OFF." : "Proposals are on."));
    if (allOff) {
      var code = codeInput();
      row.appendChild(code);
      row.appendChild(button("Turn on", null, function () {
        act(function () { return send("POST", "/api/proposals/switch", { scope: "all", on: true, code: code.value.trim() }); });
      }));
    } else {
      row.appendChild(button("Turn all proposals off", "secondary", function () {
        act(function () { return send("POST", "/api/proposals/switch", { scope: "all", on: false }); });
      }));
    }
    bar.appendChild(row);
    off.filter(function (s) { return s.scope !== "all"; }).forEach(function (s) {
      bar.appendChild(el("p", "fine", "Off: " + s.scope + (s.why ? " (" + s.why + ")" : "") + " — turn on with: approve on " + s.scope));
    });
  }

  // ---------------------------------------------------------------- waiting: large downloads and sign-ins
  function pendingRequest(a) {
    var box = el("div", "box");
    var head = el("p");
    head.appendChild(el("strong", null, "#" + a.id + " "));
    head.appendChild(document.createTextNode(a.kind === "oauth"
      ? a.subject + " (" + a.requester + ") wants to connect as the claude-ai profile"
      : a.requester + " hit the size limit with " + a.subject + " (a large download or upload)"));
    box.appendChild(head);
    box.appendChild(el("p", "fine", "Asked " + a.asks + "× · last " + when(a.last_asked_at)));
    if (a.kind === "oauth") box.appendChild(el("p", "fine", "Approve only if you clicked Connect in Claude yourself just now."));
    var row = el("div", "row");
    if (a.kind === "egress") {
      var everyone = el("input");
      everyone.type = "checkbox";
      [["hour", "Allow 1 hour"], ["day", "Allow 1 day"], ["always", "Allow always"]].forEach(function (d) {
        row.appendChild(button(d[1], null, function () {
          act(function () { return send("POST", "/api/approvals/" + a.id, { decision: "approve", duration: d[0], everyone: everyone.checked }); });
        }));
      });
      var label = el("label");
      label.appendChild(everyone);
      label.appendChild(document.createTextNode(" for every agent"));
      row.appendChild(label);
    } else {
      row.appendChild(button("Approve", null, function () {
        act(function () { return send("POST", "/api/approvals/" + a.id, { decision: "approve" }); });
      }));
    }
    row.appendChild(button("Deny", "secondary", function () {
      act(function () { return send("POST", "/api/approvals/" + a.id, { decision: "deny" }); });
    }));
    box.appendChild(row);
    return box;
  }

  // ---------------------------------------------------------------- existing
  function ruleRow(r) {
    var box = el("div", "box");
    var who = r.agent === "*" ? "every agent" : r.agent;
    box.appendChild(el("p", null, r.host + " — " + who + " — " + (r.until ? "until " + when(r.until) : "always")));
    var row = el("div", "row");
    var duration = el("select");
    [["hour", "1 hour from now"], ["day", "1 day from now"], ["always", "always"]].forEach(function (d) {
      var o = el("option", null, d[1]);
      o.value = d[0];
      o.selected = r.until ? d[0] === "day" : d[0] === "always";
      duration.appendChild(o);
    });
    var everyone = el("input");
    everyone.type = "checkbox";
    everyone.checked = r.agent === "*";
    var label = el("label");
    label.appendChild(everyone);
    label.appendChild(document.createTextNode(" every agent"));
    row.appendChild(duration);
    row.appendChild(label);
    row.appendChild(button("Save", null, function () {
      act(function () {
        return send("PATCH", "/api/approvals/rules", { host: r.host, agent: r.agent, duration: duration.value, everyone: everyone.checked });
      });
    }));
    row.appendChild(button("Remove", "secondary", function () {
      act(function () {
        return api("/api/approvals/rules?host=" + encodeURIComponent(r.host) + "&agent=" + encodeURIComponent(r.agent), { method: "DELETE" });
      });
    }));
    box.appendChild(row);
    return box;
  }

  function blockRow(b) {
    var row = el("div", "row");
    row.appendChild(el("span", null, b.subject + " — for " + b.requester + " — denied " + when(b.decided_at)));
    row.appendChild(button("Lift block", "secondary", function () {
      act(function () { return api("/api/approvals/blocks/" + b.id, { method: "DELETE" }); });
    }));
    return row;
  }

  function pastProposal(p) {
    var details = el("details", "box");
    details.appendChild(el("summary", null, "#" + p.id + " " + p.kind + " from " + p.agent + " · " + p.status +
      " · " + when((p.decided_at || p.created_at) * 1000)));
    proposalBody(details, p);
    if (p.note) details.appendChild(el("p", "fine", "Note: " + p.note));
    if (p.result) details.appendChild(el("pre", null, "exit " + p.result.exit + "\n" + (p.result.output || "")));
    return details;
  }

  function fill(id, items, render, empty) {
    var box = document.getElementById(id);
    box.replaceChildren();
    if (!items.length && empty) box.appendChild(el("p", "empty", empty));
    items.forEach(function (item) { box.appendChild(render(item)); });
  }

  // ---------------------------------------------------------------- load
  async function load() {
    try {
      var results = await Promise.all([api("/api/approvals?status=pending"), api("/api/proposals")]);
      var sites = results[0], props = results[1];
      var pending = (props.proposals || []).filter(function (p) { return p.status === "pending"; });
      var past = (props.proposals || []).filter(function (p) { return p.status !== "pending"; });
      switchBar(props);
      fill("proposals", pending, pendingProposal, props.available ? "None waiting." : "");
      fill("requests", sites.approvals, pendingRequest, "None waiting.");
      fill("rules", sites.rules, ruleRow, "None yet.");
      fill("blocks", sites.blocks, blockRow, "None.");
      fill("history", past, pastProposal, "None yet.");
      var n = pending.length + sites.approvals.length;
      tabWaiting.textContent = n ? "Waiting for you (" + n + ")" : "Waiting for you";
    } catch (err) { statusEl.textContent = err.message; }
  }

  // Don't redraw (and wipe) a code being typed or a rule being edited.
  function busy() {
    var active = document.activeElement;
    if (active && (active.tagName === "SELECT" || active.tagName === "INPUT")) return true;
    return Array.prototype.some.call(document.querySelectorAll("input[autocomplete=one-time-code]"),
      function (i) { return i.value; });
  }

  show("waiting");
  load();
  setInterval(function () { if (!document.hidden && !busy()) load(); }, 15000);
})();
