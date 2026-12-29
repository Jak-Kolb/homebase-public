/* Board posts that run as a job: the step pickers in a new post, and the steps, questions and deploy commands on a
   job's card. board.js draws the cards and hands clicks here. */
(function () {
  "use strict";

  var ALL = "__all__";
  var KINDS = ["brainstorm", "plan", "build", "check"];
  var STATUS = { waiting: "Waiting", working: "Working", switching: "Switching…", waiting_jak: "Waiting for you", failed: "Failed", done: "Finished" };

  function create(opts) {
    var esc = opts.esc;
    var bots = null, csrf = "", ranked = false;  // ranked: this account has bot roles to pick from
    var allModels = {};      // step id or compose slot -> the full model list is shown
    var confirming = {};     // thread id -> {step, change, text}, {done: true} or {changes: true, text}

    async function loadBots() {
      try {
        var got = await opts.api("/api/board/job-bots");
        bots = got.bots;
        csrf = got.csrf;
        ranked = got.ranked;
      } catch (err) { bots = bots || []; }
      return bots;
    }
    function send(method, path, body) {
      return opts.api(path, { method: method, headers: { "Content-Type": "application/json", "X-Bot-CSRF": csrf }, body: JSON.stringify(body) });
    }
    function find(name) {
      return (bots || []).filter(function (b) { return b.bot === name; })[0] || null;
    }

    // ----------------------------------------------------------- pickers

    function option(value, label, chosen) {
      return '<option value="' + esc(value) + '"' + (value === chosen ? " selected" : "") + ">" + esc(label) + "</option>";
    }
    function botLabel(b) {
      if (!b.local) return b.handle + " · cloud" + (b.state ? " · " + b.state : "");
      var used = [];
      if (b.pct_5h != null) used.push(Math.round(b.pct_5h) + "% 5h");
      if (b.pct_weekly != null) used.push(Math.round(b.pct_weekly) + "% wk");
      return b.handle + (used.length ? " · " + used.join(" / ") : "") + (b.state ? " · " + b.state : "");
    }
    function botSelect(chosen, label) {
      function group(name, local) {
        var some = bots.filter(function (b) { return b.local === local; });
        return some.length ? '<optgroup label="' + name + '">' + some.map(function (b) { return option(b.bot, botLabel(b), chosen); }).join("") + "</optgroup>" : "";
      }
      return '<select class="job-bot" aria-label="Bot for ' + esc(label) + '">' + option("", !ranked ? "Choose a bot" : chosen ? "Recommended" : "No bot yet", chosen) +
        group("On this computer", true) + group("Cloud", false) + "</select>";
    }
    function efforts(b, model) {
      return (model && b.efforts_by_model[model]) || b.efforts || [];
    }
    function modelSelects(b, model, effort, label, key) {
      if (!b) return '<span class="job-model-note">Its own model</span>';
      if (!b.can_set_model) return '<span class="job-model-note">' + esc(b.model_note) + "</span>";
      var list = b.short_models.concat(allModels[key] ? b.more_models : []);
      if (model && list.indexOf(model) < 0) list = list.concat([model]);
      var levels = efforts(b, model).slice();
      if (effort && levels.indexOf(effort) < 0) levels.push(effort);
      return '<select class="job-model" aria-label="Model for ' + esc(label) + '">' + option("", "Default model", model) +
        list.map(function (m) { return option(m, b.model_labels[m] || m, model); }).join("") +
        (b.more_models.length && !allModels[key] ? option(ALL, "Show all models…", model) : "") + "</select>" +
        '<select class="job-effort" aria-label="Effort for ' + esc(label) + '">' + option("", "Default effort", effort) +
        levels.map(function (e) { return option(e, e, effort); }).join("") + "</select>";
    }

    // ----------------------------------------------------------- a new post

    var box = document.getElementById("composeJob");
    var slots = {};  // slot -> {bot, model, effort, own: the owner changed it, why: no bot could be recommended}
    var asked = 0;
    function ticked(kind) { return box.querySelector('[data-kind="' + kind + '"]').checked; }
    function slotNames() {
      var names = KINDS.filter(ticked);
      if (box.querySelector("#jobTwo").checked) names.push("check 2");
      return names;
    }
    function drawCompose() {
      var ok = box.querySelector("#jobOk"), two = box.querySelector("#jobTwo"), names = slotNames();
      ok.disabled = !ticked("plan");
      if (ok.disabled) ok.checked = false;
      box.querySelector(".job-options").hidden = !names.length;
      box.querySelector(".job-pickers").innerHTML = names.map(function (slot) {
        var s = slots[slot] || (slots[slot] = { bot: "", model: "", effort: "", own: false, why: "" });
        var name = slot === "check" && two.checked ? "Check 1" : slot.charAt(0).toUpperCase() + slot.slice(1);
        return '<div class="job-step" data-slot="' + slot + '"><span class="job-name">' + name + "</span>" + botSelect(s.bot, name) +
          modelSelects(find(s.bot), s.model, s.effort, name, slot) + (s.why ? '<p class="job-note">' + esc(s.why) + ".</p>" : "") + "</div>";
      }).join("");
      box.querySelector("#jobQuickRow").hidden = !ranked;
      box.querySelector("#jobReset").hidden = !ranked || !names.some(function (slot) { return slots[slot].own; });
      document.querySelector('#composeForm button[type="submit"]').textContent = names.length ? "Post and start" : "Post";
    }
    function composedSteps(names) {
      return names.map(function (slot) {
        var s = slots[slot];
        return { step: slot === "check 2" ? "check" : slot, bot: s.bot, model: s.model, effort: s.effort, recommended: !s.own };
      });
    }
    // Fill the steps the owner didn't change from the ranking.
    async function recommend() {
      var names = slotNames(), mine = ++asked;
      if (!ranked || !names.length) return;
      var steps = composedSteps(names).map(function (s) { return s.recommended ? { step: s.step } : { step: s.step, bot: s.bot }; });
      var got;
      try {
        got = await send("POST", "/api/board/job-recommend", { steps: steps, two_checks: box.querySelector("#jobTwo").checked, quick: box.querySelector("#jobQuick").checked });
      } catch (err) { return; }  // the hub picks when it is posted
      if (mine !== asked) return;
      names.forEach(function (slot, i) {
        if (!slots[slot].own) slots[slot] = { bot: got.steps[i].bot, model: "", effort: "", own: false, why: got.steps[i].why };
      });
      var at = document.activeElement, row = at && at.closest(".job-pickers .job-step"), cls = row ? at.className : "";
      drawCompose();
      if (row) refocus(row.dataset.slot, cls);
    }
    function refocus(slot, cls) {
      var again = box.querySelector('[data-slot="' + slot + '"] .' + cls);
      if (again) again.focus();
    }
    async function openCompose() {
      if (!box) return;
      await loadBots();
      box.hidden = !bots.length;
      if (bots.length) { drawCompose(); recommend(); }
    }
    if (box) {
      box.addEventListener("change", function (ev) {
        var el = ev.target;
        var row = el.closest(".job-step");
        if (row) {
          var s = slots[row.dataset.slot];
          if (el.classList.contains("job-bot")) slots[row.dataset.slot] = { bot: el.value, model: "", effort: "", own: Boolean(el.value), why: "" };
          else if (el.value === ALL) allModels[row.dataset.slot] = true;
          else if (el.classList.contains("job-model")) {
            s.model = el.value;
            s.own = true;
            if (efforts(find(s.bot), s.model).indexOf(s.effort) < 0) s.effort = "";
          } else { s.effort = el.value; s.own = true; }
        }
        if (el.id === "jobQuick" && el.checked) KINDS.forEach(function (k) { box.querySelector('[data-kind="' + k + '"]').checked = k === "build" || k === "check"; });
        if (el.id === "jobTwo" && el.checked) box.querySelector('[data-kind="check"]').checked = true;
        if (el.dataset.kind === "check" && !el.checked) box.querySelector("#jobTwo").checked = false;
        var cls = row ? el.className : "";
        drawCompose();
        if (row) refocus(row.dataset.slot, cls);
        if (el.id !== "jobOk" && el.value !== ALL) recommend();
      });
      box.querySelector("#jobReset").addEventListener("click", function () {
        slots = {};
        drawCompose();
        recommend();
      });
    }
    // What the new post sends as "job", or null for a plain post.
    function composed() {
      if (!box || box.hidden) return null;
      var names = slotNames();
      if (!names.length) return null;
      return {
        steps: composedSteps(names),
        quick: box.querySelector("#jobQuick").checked,
        wait_for_ok: box.querySelector("#jobOk").checked,
        two_checks: box.querySelector("#jobTwo").checked,
      };
    }
    function resetCompose() {
      if (!box) return;
      box.querySelectorAll('input[type="checkbox"]').forEach(function (c) { c.checked = false; });
      slots = {};
      drawCompose();
    }

    // ----------------------------------------------------------- a job's card

    function button(act, label, cls) {
      return '<button type="button" class="small ' + (cls || "") + '" data-job="' + act + '">' + label + "</button>";
    }
    function postLink(id, text) { return '<a href="#post-' + id + '">' + text + "</a>"; }

    function stepHtml(t, s, canEdit) {
      var job = t.job, b = find(s.bot);
      var fixed = s.status === "done" || s.status === "failed" || s.status === "waiting_jak" || job.state === "done" || !canEdit || !bots || !bots.length;
      var h = '<div class="job-step is-' + s.status + '" data-step="' + s.id + '"><span class="job-name">' + esc(s.name) + "</span>";
      if (fixed) {
        h += '<span class="job-fixed">' + esc(s.bot_handle || "No bot yet") +
          (s.model || s.effort ? " · " + esc([s.model, s.effort].filter(Boolean).join(", ")) : "") + "</span>";
      } else {
        h += botSelect(s.bot, s.name) + modelSelects(b, s.model, s.effort, s.name, s.id);
      }
      h += '<span class="job-status">' + STATUS[s.status] + "</span>";
      var notes = [];
      if (s.wait_reason && s.status !== "done") notes.push(esc(s.wait_reason));
      if (s.artifact_path && s.status === "done") {
        notes.push(/^https?:\/\//.test(s.artifact_path) ? '<a href="' + esc(s.artifact_path) + '" target="_blank" rel="noopener noreferrer">' + esc(s.artifact_path) + "</a>"
          : "<code>" + esc(s.artifact_path) + "</code>");
      }
      if (s.remark_post_id && (s.status === "done" || s.status === "failed")) notes.push(postLink(s.remark_post_id, "Remark"));
      if (notes.length) h += '<p class="job-note">' + notes.join(" · ") + "</p>";
      var ask = confirming[t.id];
      if (ask && ask.step === s.id) {
        h += '<div class="job-confirm" role="group" aria-label="Confirm"><p>' + esc(ask.text) + "</p>" + button("confirm-step", "Confirm") + button("cancel", "Cancel", "secondary") + "</div>";
      }
      return h + "</div>";
    }

    function bannerHtml(t, canEdit) {
      var job = t.job, ask = confirming[t.id] || {};
      if (!canEdit) return "";
      if (ask.changes) {
        return '<div class="job-banner job-confirm"><label>What should change in the plan?<textarea class="short job-changes" rows="3" maxlength="1200">' + esc(ask.text) +
          "</textarea></label><div>" + button("send-changes", "Send") + button("cancel", "Cancel", "secondary") + "</div></div>";
      }
      if (job.state === "waiting_ok") return '<div class="job-banner"><p>The plan is finished and needs your OK.</p>' + button("ok", "OK, continue") + button("changes", "Request changes", "secondary") + "</div>";
      if (job.state === "waiting_jak") {
        return '<div class="job-banner"><p>This job waits for your answer. ' + (job.waiting_post_id ? postLink(job.waiting_post_id, "Read the question") : "") + "</p>" +
          button("answer", "Reply") + "</div>";
      }
      if (job.state === "escalated") {
        var built = job.steps.some(function (s) { return s.kind !== "check"; });
        return '<div class="job-banner"><p>The check failed twice. You decide what happens.</p>' + (built ? button("retry_build", "Send back to the builder") : "") +
          button("continue", "Accept and continue", "secondary") + "</div>";
      }
      if (job.state === "waiting_done") return '<div class="job-banner is-good"><p>Every step is finished.</p></div>';
      return "";
    }

    function releaseHtml(t, canEdit) {
      var r = t.job.release_script;
      if (!r || t.job.state === "done") return "";
      var h = '<section class="job-release" aria-label="Commands to put it live"><h3>Put it live</h3>';
      if (r.stale) {
        h += '<div class="job-banner"><p>Out of date. ' + esc(r.moved.map(function (m) { return m.repo + " was built on " + m.built + ", now " + m.live + " is live"; }).join("; ")) +
          ".</p>" + (canEdit && t.job.state === "ready_to_deploy" ? button("rebuild", "Rebuild on live") : "") + "</div>";
      }
      [["deploy_script", "Deploy"], ["push_script", "Push"], ["restart_steps", "Restart"]].forEach(function (part) {
        if (r[part[0]]) {
          h += '<div class="job-script"><div><strong>' + part[1] + "</strong>" + '<button type="button" class="small secondary" data-job="copy" data-part="' + part[0] +
            '" aria-label="Copy ' + part[1].toLowerCase() + ' commands">Copy</button></div><pre tabindex="0">' + esc(r[part[0]]) + "</pre></div>";
        }
      });
      return h + "</section>";
    }

    function doneHtml(t) {
      if (!(confirming[t.id] || {}).done) return "";
      var job = t.job, says = [];
      var left = job.steps.filter(function (s) { return s.status !== "done"; }).map(function (s) { return s.name; });
      if (left.length) says.push("Not finished yet: " + left.join(", ") + ".");
      if (job.release_script) says.push("Only mark it done once it is live.");
      says.push("This " + (job.memory_draft_name ? "saves the memory “" + job.memory_draft_name + "”, " : "") + "closes the post and archives " +
        job.open_chats + (job.open_chats === 1 ? " chat." : " chats."));
      return '<div class="job-banner job-confirm job-done"><p>' + esc(says.join(" ")) + "</p>" +
        '<button type="button" class="small" data-act="done" data-sure="1">Mark done</button>' + button("cancel", "Cancel", "secondary") + "</div>";
    }

    function cardHtml(t, canEdit) {
      return '<div class="job" data-state="' + esc(t.job.state) + '">' + bannerHtml(t, canEdit) + '<div class="job-steps">' +
        t.job.steps.map(function (s) { return stepHtml(t, s, canEdit); }).join("") + "</div>" + releaseHtml(t, canEdit) + "</div>";
    }

    async function patchStep(t, step, change) {
      delete confirming[t.id];
      await send("PATCH", "/api/board/" + t.id + "/job/steps/" + step, change);
      await opts.reload();
    }

    // A pick on a card: a step that hasn't started changes at once, a running one asks first.
    async function changed(t, el) {
      var id = Number(el.closest(".job-step").dataset.step);
      var s = t.job.steps.filter(function (x) { return x.id === id; })[0], b = find(s.bot), change;
      if (el.value === ALL) { allModels[id] = true; opts.redraw(); return; }
      if (el.classList.contains("job-bot")) change = { bot: el.value };
      else if (el.classList.contains("job-model")) change = { model: el.value, effort: efforts(b, el.value).indexOf(s.effort) < 0 ? "" : s.effort };
      else change = { model: s.model, effort: el.value };
      if (s.status === "waiting") return patchStep(t, id, change);
      var to = change.bot === undefined ? null : find(change.bot);
      confirming[t.id] = { step: id, change: change, text: change.bot === undefined
        ? "Change " + s.name + " to " + ((change.model && b.model_labels[change.model]) || change.model || "the default model") + (change.effort ? ", " + change.effort : "") +
          "? " + s.bot_handle + " is compacted and restarted once it is idle."
        : "Hand " + s.name + " from " + s.bot_handle + " to " + (to ? to.handle : "the recommended bot") + "? Its files are saved first." };
      opts.redraw();
      var go = document.querySelector('.thread[data-id="' + t.id + '"] [data-job="confirm-step"]');
      if (go) go.focus();
    }

    async function clicked(t, btn) {
      var act = btn.dataset.job, base = "/api/board/" + t.id + "/job/";
      if (act === "cancel") { delete confirming[t.id]; opts.redraw(); return; }
      if (act === "copy") {
        var ok = await copy(t.job.release_script[btn.dataset.part], btn.closest(".job-script").querySelector("pre"));
        btn.textContent = ok ? "Copied" : "Selected, copy it";
        setTimeout(function () { btn.textContent = "Copy"; }, 2000);
        return;
      }
      if (act === "changes") {
        confirming[t.id] = { changes: true, text: "" };
        opts.redraw();
        document.querySelector('.thread[data-id="' + t.id + '"] .job-changes').focus();
        return;
      }
      if (act === "answer") { opts.reply(t, t.job.waiting_post_id); return; }
      if (act === "send-changes") {
        var text = btn.closest(".job-confirm").querySelector("textarea").value.trim();
        if (!text) return;
      }
      btn.disabled = true;
      if (act === "confirm-step") return patchStep(t, confirming[t.id].step, confirming[t.id].change);
      if (act === "ok") await send("POST", base + "ok", {});
      else if (act === "send-changes") await send("POST", base + "ok", { changes: text });
      else if (act === "rebuild") await send("POST", base + "rebuild", {});
      else await send("POST", base + "escalated", { action: act });
      delete confirming[t.id];
      await opts.reload();
    }

    // The clipboard needs https; without it the text is selected, ready to copy.
    async function copy(text, pre) {
      try { await navigator.clipboard.writeText(text); return true; } catch (err) {}
      var range = document.createRange(), sel = window.getSelection();
      range.selectNodeContents(pre);
      sel.removeAllRanges();
      sel.addRange(range);
      try { return document.execCommand("copy"); } catch (err) { return false; }
    }

    document.addEventListener("input", function (ev) {
      if (!ev.target.classList.contains("job-changes")) return;
      confirming[ev.target.closest(".thread").dataset.id].text = ev.target.value;
    });

    return {
      loadBots: loadBots, openCompose: openCompose, composed: composed, resetCompose: resetCompose, cardHtml: cardHtml, doneHtml: doneHtml,
      changed: changed, clicked: clicked,
      send: send,
      askDone: function (t) {
        confirming[t.id] = { done: true };
        opts.redraw();
        document.querySelector('.thread[data-id="' + t.id + '"] .job-done').scrollIntoView({ block: "nearest" });
      },
      forget: function (t) { delete confirming[t.id]; },
      busy: function () { return Boolean(document.querySelector(".feed .job-step select:focus, .feed .job-confirm")); },
    };
  }

  window.HomebaseJobs = { create: create };
})();
