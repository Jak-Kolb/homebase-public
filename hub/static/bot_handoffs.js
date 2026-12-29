/* Bot Handoffs page (admin-only): off switch, real queued fake-95% drill, usage pools & holds, handoff history. */
(function () {
  const errEl = document.getElementById("bhError");
  const stateEl = document.getElementById("bhStateLabel");
  const toggleBtn = document.getElementById("bhToggleBtn");
  const drillBtn = document.getElementById("bhDrillBtn");
  const drillMsg = document.getElementById("bhDrillMsg");
  const threshEl = document.getElementById("bhThresholds");
  const poolRows = document.getElementById("bhPoolRows");
  const rowsEl = document.getElementById("bhRows");
  const emptyEl = document.getElementById("bhEmpty");
  let currentEnabled = true;
  let activeDrillId = null;
  let drillPollTimer = null;
  let drillStartedAt = 0;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  }

  function showErr(msg) {
    if (!errEl) return;
    errEl.textContent = msg || "";
    errEl.hidden = !msg;
  }

  function fmtPct(v) {
    return v == null ? "—" : Math.round(v) + "%";
  }

  function fmtBytes(n) {
    if (!n) return "0 B";
    return n < 1024 ? n + " B" : (n / 1024).toFixed(1) + " KB";
  }

  function fmtArtifacts(h) {
    const parts = [];
    if (h.has_patch) parts.push("patch " + fmtBytes(h.patch_bytes));
    if (h.has_bundle) parts.push("bundle " + fmtBytes(h.bundle_bytes));
    if (h.withheld_reason) parts.push("note: " + h.withheld_reason);
    return parts.join(", ");
  }

  function stopDrillPoll() {
    if (drillPollTimer) {
      clearTimeout(drillPollTimer);
      drillPollTimer = null;
    }
    activeDrillId = null;
  }

  function updateDrillStatus(data) {
    const drills = data.drills || [];
    if (!activeDrillId) {
      const latest = drills[0];
      if (!latest) return;
      if (latest.status === "failed") {
        drillMsg.className = "error small";
        drillMsg.textContent = "Last drill #" + latest.id + " (" + latest.from_bot + " → " + latest.to_bot + ") failed" + (latest.error ? ": " + latest.error : ".");
      } else if (latest.status === "queued" || latest.status === "running") {
        drillMsg.className = "muted small";
        drillMsg.textContent = "Drill #" + latest.id + " (" + latest.from_bot + " → " + latest.to_bot + "): " + latest.status + "…";
      }
      return;
    }
    const d = drills.find((x) => x.id === activeDrillId);
    if (!d) return;
    const h = (data.handoffs || []).find((x) => x.id === d.handoff_id);
    if (d.status === "done") {
      drillMsg.className = "muted small";
      drillMsg.textContent = "Drill #" + d.id + " done: handoff #" + d.handoff_id + " (" + d.from_bot + " → " + d.to_bot + ") completed by receiver.";
      stopDrillPoll();
    } else if (d.status === "failed") {
      drillMsg.className = "error small";
      drillMsg.textContent = "Drill #" + d.id + " failed" + (d.error ? ": " + d.error : ".");
      stopDrillPoll();
    } else if (Date.now() - drillStartedAt > 360000) {
      const waitWho = d.status === "queued" ? ("@" + d.from_bot + " runner to publish") : ("@" + d.to_bot + " to accept/complete");
      drillMsg.textContent = "Drill #" + d.id + " UI poll timed out after 6 min (still waiting for " + waitWho + "; status: " + d.status + (h ? ", handoff #" + h.id + " " + h.status : "") + ").";
      stopDrillPoll();
    } else {
      const elapsedSec = Math.round((Date.now() - drillStartedAt) / 1000);
      const step = d.status === "queued"
        ? ("waiting for @" + d.from_bot + " runner tick to publish (" + elapsedSec + "s)…")
        : (h && h.status === "accepted"
          ? ("handoff #" + d.handoff_id + " accepted by @" + d.to_bot + ", waiting for completion (" + elapsedSec + "s)…")
          : ("handoff #" + d.handoff_id + " offered to @" + d.to_bot + ", waiting for wake & accept (" + elapsedSec + "s)…"));
      drillMsg.textContent = "Drill #" + d.id + ": " + step;
      drillPollTimer = setTimeout(load, 2000);
    }
  }

  async function toggleHold(handle, nextHeld) {
    showErr("");
    try {
      const res = await fetch("/api/bot-handoffs/hold", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ handle, held: nextHeld }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Hold update failed (" + res.status + ")");
      await load();
    } catch (e) {
      showErr(e.message || String(e));
    }
  }

  async function load() {
    showErr("");
    try {
      const res = await fetch("/api/bot-handoffs", { credentials: "same-origin" });
      if (!res.ok) throw new Error("Failed to load bot handoffs (" + res.status + ")");
      const data = await res.json();
      currentEnabled = Boolean(data.enabled);
      if (data.config_error) {
        showErr(data.config_error);
        toggleBtn.disabled = true;
      } else {
        toggleBtn.disabled = false;
      }
      stateEl.textContent = "Automatic handoffs are " + (currentEnabled ? "on" : "off");
      toggleBtn.textContent = currentEnabled ? "Turn off" : "Turn on";
      const cfg = data.config || {};
      threshEl.textContent =
        "A bot hands over at " + cfg.trigger_5h_pct + "% of its 5-hour limit or " + cfg.trigger_weekly_pct + "% of its week, to one under " +
        cfg.headroom_5h_pct + "% and " + cfg.headroom_weekly_pct + "%. The same work moves at most " + cfg.max_moves + " times.";

      const holds = data.holds || {};
      const pools = data.pools || [];
      const seenBots = new Set(pools.map((p) => p.bot_handle));
      const allRows = pools.slice();
      for (const hBot of Object.keys(holds)) {
        if (!seenBots.has(hBot)) {
          seenBots.add(hBot);
          allRows.push({ pool: "—", bot_handle: hBot, cli: "—", pct_5h: null, pct_weekly: null, status: "can't read limit", stale: true });
        }
      }
      for (const rBot of (cfg.receiver_order || [])) {
        if (!seenBots.has(rBot)) {
          seenBots.add(rBot);
          allRows.push({ pool: "—", bot_handle: rBot, cli: "—", pct_5h: null, pct_weekly: null, status: "can't read limit", stale: true });
        }
      }

      if (!allRows.length) {
        poolRows.innerHTML = "<tr><td colspan='5' class='muted'>No usage readings recorded yet.</td></tr>";
      } else {
        poolRows.innerHTML = allRows.map((p) => {
          const h = holds[p.bot_handle] || {};
          const isHeld = Boolean(h.held);
          const holdLabel = isHeld ? "On hold" + (h.reason ? ": " + h.reason : "") : "";
          const stText = (p.status === "can't read limit" || p.status === "unknown" || p.stale) ? "can't read limit" : p.status;
          const btnText = isHeld ? "Unhold" : "Hold";
          const state = [stText === "ok" ? "" : stText, holdLabel].filter(Boolean).join(", ") || "ok";
          return "<tr><td title='" + esc(p.cli) + "'>" + esc(p.bot_handle) + (p.pool === "—" ? "" : "<br><span class='muted bh-pool'>" + esc(p.pool) + "</span>") +
            "</td><td>" + esc(fmtPct(p.pct_5h)) + "</td><td>" + esc(fmtPct(p.pct_weekly)) + "</td><td>" + esc(state) +
            "</td><td><button type='button' class='secondary small bh-hold-btn' data-handle='" + esc(p.bot_handle) +
            "' data-next-held='" + (isHeld ? "false" : "true") + "'>" + btnText + "</button></td></tr>";
        }).join("");
        poolRows.querySelectorAll(".bh-hold-btn").forEach((btn) => {
          btn.addEventListener("click", () => {
            toggleHold(btn.dataset.handle, btn.dataset.nextHeld === "true");
          });
        });
      }

      const items = data.handoffs || [];
      emptyEl.hidden = items.length > 0;
      rowsEl.innerHTML = items.map((h) =>
        "<tr><td>" + esc(h.goal) + "<br><span class='muted'>" +
        esc(["#" + h.id + (h.is_drill ? " (test)" : ""), h.repo, h.branch, fmtArtifacts(h)].filter(Boolean).join(", ")) +
        "</span></td><td>" + esc(h.from_bot) + " to " + esc(h.to_bot || "(waiting)") + "</td><td>" + esc(h.reason) + "</td><td>" + esc(h.status) +
        "</td><td class='muted'>" + esc(h.updated_at) + "</td></tr>"
      ).join("");

      updateDrillStatus(data);
    } catch (e) {
      showErr(e.message || String(e));
    }
  }

  toggleBtn.addEventListener("click", async () => {
    showErr("");
    try {
      const res = await fetch("/api/bot-handoffs/toggle", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enabled: !currentEnabled }),
      });
      if (!res.ok) throw new Error("Toggle failed (" + res.status + ")");
      await load();
    } catch (e) {
      showErr(e.message || String(e));
    }
  });

  drillBtn.addEventListener("click", async () => {
    showErr("");
    stopDrillPoll();
    drillMsg.textContent = "Starting a test handoff…";
    try {
      const res = await fetch("/api/bot-handoffs/drill", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ queue_only: true }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "Drill failed (" + res.status + ")");
      if (data.drill_id) {
        activeDrillId = data.drill_id;
        drillStartedAt = Date.now();
        drillMsg.textContent = "Drill #" + data.drill_id + " queued (" + data.from_bot + " → " + data.to_bot + ")…";
        await load();
      } else if (data.handoff) {
        drillMsg.textContent = "Drill OK: #" + data.handoff.id + " (" + data.handoff.status + ")";
        await load();
      }
    } catch (e) {
      drillMsg.textContent = "";
      showErr(e.message || String(e));
    }
  });

  load();
})();
