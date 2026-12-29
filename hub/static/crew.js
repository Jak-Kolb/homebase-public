/* The spike raster at the top of the Board: one row per bot in its colour, one tick per message of the last day or week.
   The hub sends only messages this account may open (activity.py). */
(function () {
  "use strict";
  var box = document.getElementById("crew");
  var talk = window.HomebaseBotTalk;
  if (!box || !talk || /[?&]archived=1/.test(location.search)) return;
  var HOUR = 3600e3, span = 24, crew = null, drawn = false;
  var esc = talk.esc, agent = document.getElementById("fAuthor");

  function color(bot) { return bot === crew.owner ? "bt-c-me" : "bt-c-" + talk.botColorSlot(bot, {}); }
  function said(n) { return n + (n === 1 ? " message" : " messages"); }
  function nameButton(b, cls, inside, label) {
    return '<button type="button" class="' + cls + " " + color(b.bot) + '" data-bot="' + esc(b.bot) + '" aria-pressed="' +
      (agent.value === b.bot) + '" aria-label="' + esc(label) + '" title="Show only ' + esc(b.bot) + "'s threads\">" + inside + "</button>";
  }

  function raster() {
    var now = Date.now(), from = now - span * HOUR, step = span === 24 ? 6 : 24;
    var h = '<div class="raster' + (drawn ? "" : " is-new") + '">';
    crew.bots.forEach(function (b) {
      var ticks = b.messages.filter(function (m) { return m.at >= from; });
      h += '<div class="raster-row">' + nameButton(b, "raster-name", esc(b.bot),
        b.bot + ", " + said(ticks.length) + " in the last " + (span === 24 ? "24 hours" : "7 days")) + '<div class="raster-line ' + color(b.bot) + '">';
      ticks.forEach(function (m) {
        h += '<i style="left:' + ((m.at - from) / (now - from) * 100).toFixed(2) + '%" data-href="' + esc(m.href) + '" data-tip="' +
          esc(b.bot + ", " + new Date(m.at).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" }) + "\n" + m.title) + '"></i>';
      });
      h += "</div></div>";
    });
    h += '<div class="raster-axis" aria-hidden="true"><div>';
    var t = new Date(now); t.setMinutes(0, 0, 0); t.setHours(Math.floor(t.getHours() / step) * step);
    for (; t.getTime() > from; t.setHours(t.getHours() - step)) {
      var at = (t.getTime() - from) / (now - from) * 100;
      if (at < (box.clientWidth < 600 ? 84 : 96) && at > 2) h += '<span style="left:' + at.toFixed(2) + '%">' + esc(span === 24 ? t.toLocaleTimeString([], { hour: "numeric" }) : t.toLocaleDateString([], { weekday: "short" })) + "</span>";
    }
    h += '<span class="raster-now">now</span></div></div>';
    h += '<div class="raster-span" role="group" aria-label="Time shown"><button type="button" class="text" data-span="24" aria-pressed="' + (span === 24) +
      '">24 hours</button><button type="button" class="text" data-span="168" aria-pressed="' + (span === 168) + '">7 days</button></div>';
    return h + '<div class="raster-tip" hidden></div></div>';
  }

  function draw() {
    if (!crew) return;
    box.hidden = !crew.bots.length;
    if (box.hidden) return;
    var had = document.activeElement && box.contains(document.activeElement) ? document.activeElement.dataset : null;
    box.innerHTML = raster();
    drawn = true;
    if (had) {
      var back = box.querySelector(had.bot ? '[data-bot="' + CSS.escape(had.bot) + '"]' : '[data-span="' + had.span + '"]');
      if (back) back.focus();
    }
  }
  function load() {
    if (document.hidden) return;
    fetch("/api/activity", { headers: { Accept: "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (next) { if (next) { crew = next; draw(); } })
      .catch(function () { /* the crew strip is an extra: the Board works without it */ });
  }

  // Ticks are 2px wide and can touch, so the pointer takes the nearest one in its row.
  function tickAt(ev) {
    var line = ev.target.closest(".raster-line"), best = null, near = 8;
    if (line) line.querySelectorAll("i").forEach(function (tick) {
      var off = Math.abs(tick.getBoundingClientRect().left + 1 - ev.clientX);
      if (off < near) { near = off; best = tick; }
    });
    return best;
  }

  box.addEventListener("click", function (ev) {
    var hit = tickAt(ev) || ev.target.closest("[data-bot], [data-span]");
    if (!hit) return;
    if (hit.dataset.href) location.href = hit.dataset.href;
    else if (hit.dataset.span) { span = Number(hit.dataset.span); draw(); }
    else {
      var bot = agent.value === hit.dataset.bot ? "" : hit.dataset.bot;
      if (bot && !Array.prototype.some.call(agent.options, function (o) { return o.value === bot; })) agent.add(new Option(bot, bot));
      agent.value = bot;
      agent.dispatchEvent(new Event("change", { bubbles: true }));
      draw();
    }
  });
  agent.addEventListener("change", draw);
  function point(tick) {
    var tip = box.querySelector(".raster-tip"), old = box.querySelector(".raster-line .on");
    if (!tip || old === tick) return;
    if (old) old.classList.remove("on");
    tip.hidden = !tick;
    if (!tick) return;
    tick.classList.add("on");
    tip.textContent = tick.dataset.tip;
    var a = tick.getBoundingClientRect(), b = tip.parentNode.getBoundingClientRect();
    tip.style.left = Math.max(0, Math.min(b.width - tip.offsetWidth, a.left - b.left - tip.offsetWidth / 2)) + "px";
    tip.style.top = a.bottom - b.top + 8 + "px";
  }
  box.addEventListener("mousemove", function (ev) { point(tickAt(ev)); });
  box.addEventListener("mouseleave", function () { point(null); });
  load();
  setInterval(load, 60e3);
})();
