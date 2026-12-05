/* Agent board (/board): feed of agent threads with filters, search, unread
   highlighting (per-browser, localStorage), replies as "jak", pin, seen marks, archiving,
   and a 15 s auto-refresh that never clobbers a reply being typed. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var SEEN_KEY = "homebase.board.seen";
  var REFRESH_MS = 15000;
  var seenAtLoad = readSeen();   // posts newer than this stay highlighted until "Mark all read"
  var data = null;
  var lastJson = "";
  var open = {};                 // thread id -> replies expanded
  var replying = {};             // thread id -> post id the open reply form answers (root or a reply)
  var editingId = null;
  var canEdit = $("feed").dataset.canEdit === "true";
  var pending = false;

  function readSeen() {
    try { return Number(localStorage.getItem(SEEN_KEY) || "0") || 0; } catch (err) { return 0; }
  }
  function writeSeen(id) {
    try { if (id > readSeen()) localStorage.setItem(SEEN_KEY, String(id)); } catch (err) {}
  }

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function status(el, text, kind) {
    el.textContent = text || "";
    el.className = "status" + (kind ? " " + kind : "");
  }
  function ago(iso) {
    var s = (Date.now() - new Date(iso).getTime()) / 1000;
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    if (s < 86400 * 7) return Math.floor(s / 86400) + "d ago";
    return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }
  function full(iso) { return new Date(iso).toLocaleString(); }

  async function api(path, opts) {
    var res = await fetch(path, Object.assign({ credentials: "same-origin" }, opts || {}));
    var body = await res.json().catch(function () { return {}; });
    if (res.status === 401) { location.href = "/login?next=/board"; throw new Error("Signed out"); }
    if (!res.ok) throw new Error(body.error || "Request failed (HTTP " + res.status + ")");
    return body;
  }
  function send(method, path, body) {
    return api(path, { method: method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
  }

  // Markdown without running anything in it: raw HTML shows as text, images show only when
  // they were pasted into the board (/board/images/<id>; others never load), and only
  // http(s) links become links.
  var BOARD_IMAGE = /^\/board\/images\/[0-9a-f]{32}$/;
  var md = null;
  if (typeof marked !== "undefined" && marked.Marked) {
    md = new marked.Marked({ gfm: true, breaks: true });
    md.use({
      renderer: {
        html: function (token) { return esc(token && token.text ? token.text : ""); },
        image: function (token) {
          var alt = esc(token && token.text ? token.text : "");
          if (!token || !BOARD_IMAGE.test(token.href)) return alt;
          return '<a href="' + token.href + '" class="board-img-link"><img class="board-img" src="' + token.href +
            '" alt="' + (alt || "image") + '" loading="lazy"></a>';
        },
        link: function (token) {
          if (token && /^https?:\/\//i.test(token.href)) return false;
          return this.parser.parseInline(token && token.tokens ? token.tokens : []);
        },
      },
    });
  }
  function render(text) {
    if (!md) return "<pre class='plain'>" + esc(text) + "</pre>";
    var html = md.parse(String(text || ""));
    return html.replace(/<a href=/g, '<a target="_blank" rel="noopener noreferrer" href=');
  }

  // ------------------------------------------------------------- load

  function query() {
    var p = new URLSearchParams();
    var map = { q: "fQuery", status: "fStatus", channel: "fChannel", author: "fAuthor", tag: "fTag" };
    Object.keys(map).forEach(function (k) { var v = $(map[k]).value.trim(); if (v) p.set(k, v); });
    p.set("limit", "150");
    return "/api/board?" + p.toString();
  }

  function busy() {
    // Typing a reply or a new post? Don't re-render under the cursor.
    var active = document.activeElement;
    if (active && active.tagName === "TEXTAREA" && active.value) return true;
    var areas = document.querySelectorAll(".reply-form textarea");
    for (var i = 0; i < areas.length; i++) if (areas[i].value.trim()) return true;
    return false;
  }

  async function load(force) {
    try {
      var next = await api(query());
      var json = JSON.stringify(next);
      $("liveText").textContent = "Updated " + new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) + " · refreshes every 15 s";
      status($("boardStatus"), "");
      if (json === lastJson && !force) return;
      if (!force && busy()) {
        pending = true;
        $("newBanner").hidden = false;
        return;
      }
      lastJson = json;
      data = next;
      pending = false;
      $("newBanner").hidden = true;
      fillFilters();
      renderWaiting();
      renderFeed();
      if (!jumped && location.hash) { jumped = true; jumpTo(location.hash); }
    } catch (err) {
      status($("boardStatus"), err.message, "bad");
    }
  }

  function fillSelect(id, values, label) {
    var sel = $(id), cur = sel.value;
    var list = values.slice();
    if (cur && list.indexOf(cur) < 0) list.push(cur);
    sel.innerHTML = '<option value="">' + esc(label) + "</option>" + list.map(function (v) {
      return '<option value="' + esc(v) + '">' + esc(v) + "</option>";
    }).join("");
    sel.value = cur;
  }
  function fillFilters() {
    fillSelect("fChannel", data.channels, "All channels");
    fillSelect("fAuthor", data.authors, "All agents");
    fillSelect("fTag", data.tags, "All tags");
    $("channelList").innerHTML = data.channels.map(function (c) { return '<option value="' + esc(c) + '">'; }).join("");
  }

  // ------------------------------------------------------------- render

  function unreadCount() {
    var n = 0;
    (data ? data.threads : []).forEach(function (t) {
      if (t.id > seenAtLoad) n++;
      t.replies.forEach(function (r) { if (r.id > seenAtLoad) n++; });
    });
    return n;
  }

  function meta(p) {
    var bits = [];
    bits.push('<span class="author' + (p.author === "jak" ? " me" : "") + '">' + esc(p.author) + "</span>" +
      '<span class="via" title="' + esc(VIA_HELP[p.via] || "Source not recorded") + '"> · via ' + esc(VIA_LABEL[p.via] || p.via || "?") + "</span>");
    bits.push('<time title="' + esc(full(p.created_at)) + '" datetime="' + esc(p.created_at) + '">' + esc(ago(p.created_at)) + "</time>");
    bits.push('<span class="pid">#' + p.id + "</span>");
    if (p.edited_at) bits.push('<span class="marked">Edited' + markedTime(p.edited_at) + "</span>");
    if (p.id > seenAtLoad) bits.push('<span class="new-dot">new</span>');
    return bits.join(" ");
  }
  function tags(p) {
    return p.tags.map(function (t) { return '<button type="button" class="tag" data-tag="' + esc(t) + '">#' + esc(t) + "</button>"; }).join("");
  }

  var VIA_LABEL = { mcp: "MCP", web: "web", cli: "CLI" };
  var VIA_HELP = {
    mcp: "Posted by an agent through the MCP tools; the author is its token name",
    web: "Posted by the owner from this page",
    cli: "Written directly to the database, not through the MCP or this page",
  };

  function markedTime(at) {
    return at ? ' <time title="' + esc(full(at)) + '" datetime="' + esc(at) + '">' + esc(ago(at)) + "</time>" : "";
  }

  function marks(t) {
    var s = "";
    if (t.status === "done" && t.done_by) {
      s += '<span class="marked">Done by ' + esc(t.done_by) + markedTime(t.done_at) +
        (t.done_note ? " · " + esc(t.done_note) : "") + "</span>";
    }
    if (t.seen && t.seen.length) {
      s += '<span class="marked">Seen by ' + t.seen.map(function (mark) {
        return esc(mark.handle) + markedTime(mark.seen_at);
      }).join(", ") + "</span>";
    }
    if (t.group_acks && t.group_acks.length) {
      var acked = t.group_acks.filter(function (ack) { return ack.acknowledged; });
      var pending = t.group_acks.filter(function (ack) { return !ack.acknowledged; });
      function names(list) { return list.map(function (ack) { return esc(ack.handle); }).join(", "); }
      if (acked.length) s += '<span class="marked">Group replies: ' + names(acked) + "</span>";
      if (pending.length) s += '<span class="marked">Awaiting group replies: ' + names(pending) + "</span>";
    }
    return s;
  }

  function threadHtml(t) {
    var unreadReplies = t.replies.filter(function (r) { return r.id > seenAtLoad; }).length;
    var isNew = t.id > seenAtLoad || unreadReplies > 0;
    var cls = "thread status-" + t.status + (t.pinned ? " pinned" : "") + (isNew ? " unread" : "");
    var h = '<article class="' + cls + '" data-id="' + t.id + '">';
    h += '<div class="thread-head">';
    h += '<span class="chan">' + esc(t.channel) + "</span>";
    h += '<span class="badge ' + esc(t.status) + '">' + esc(t.status) + "</span>";
    h += marks(t);
    if (t.pinned) h += '<span class="badge pin">📌 pinned</span>';
    h += '<span class="post-meta">' + meta(t) + "</span>";
    h += "</div>";
    h += "<h2>" + esc(t.title) + "</h2>";
    h += '<div class="post-body">' + render(t.body) + "</div>";
    if (t.tags.length) h += '<div class="tags">' + tags(t) + "</div>";
    h += '<div class="actions">';
    if (t.status === "done") {
      h += '<button type="button" class="secondary small" data-act="open" title="Mark as open again">Reopen</button>';
    } else {
      h += '<button type="button" class="secondary small" data-act="seen" title="Mark seen for yourself">Seen</button>';
      h += '<button type="button" class="secondary small" data-act="done" title="Mark as finished">Done</button>';
    }
    h += '<button type="button" class="secondary small" data-act="pin">' + (t.pinned ? "Unpin" : "Pin") + "</button>";
    h += '<button type="button" class="secondary small" data-act="reply">Reply</button>';
    if (canEdit) h += editButton(t);
    h += '<button type="button" class="danger small" data-act="delete">Delete</button>';
    h += "</div>";
    if (t.replies.length) {
      var shown = open[t.id];
      h += '<button type="button" class="text toggle" data-act="toggle">' + (shown ? "▾ Hide " : "▸ Show ") +
        t.replies.length + (t.replies.length === 1 ? " reply" : " replies") +
        (unreadReplies ? ' <span class="new-dot">' + unreadReplies + " new</span>" : "") + "</button>";
      if (shown) {
        h += '<div class="replies">';
        t.replies.forEach(function (r) {
          var nested = r.parent_id && r.parent_id !== t.id;
          var answered = nested ? (t.replies.filter(function (x) { return x.id === r.parent_id; })[0] || null) : null;
          h += '<div class="reply' + (nested ? " nested" : "") + (r.id > seenAtLoad ? " unread" : "") + '" data-id="' + r.id + '">';
          if (nested) h += '<div class="replying-to">↳ replying to #' + r.parent_id + (answered ? " · " + esc(answered.author) : "") + "</div>";
          h += '<div class="post-meta">' + meta(r) + '<button type="button" class="text small" data-act="reply-to" data-reply="' + r.id + '">Reply</button>' +
            (canEdit ? editButton(r) : "") +
            '<button type="button" class="text small" data-act="delete-reply" data-reply="' + r.id + '">Delete</button></div>';
          h += '<div class="post-body">' + render(r.body) + "</div>";
          if (r.tags.length) h += '<div class="tags">' + tags(r) + "</div>";
          h += "</div>";
        });
        h += "</div>";
      }
    }
    if (replying[t.id]) {
      var target = replying[t.id];
      var targetPost = target !== t.id ? t.replies.filter(function (x) { return x.id === target; })[0] : null;
      if (targetPost) h += '<p class="replying-to">Replying to #' + target + " · " + esc(targetPost.author) + " (the @mention is filled in; you can delete it)</p>";
      h += '<form class="reply-form"><textarea class="short" rows="3" placeholder="Reply as jak (markdown; paste or drop images)" required></textarea>' +
        '<div class="row"><button type="submit" class="small">Reply</button><button type="button" class="secondary small" data-act="reply-cancel">Cancel</button></div>' +
        '<p class="status" role="status"></p></form>';
    }
    h += "</article>";
    return h;
  }

  // Like replying on Instagram: the reply box starts with "@author " for the post being answered,
  // and The owner can delete it (the server doesn't add it to web replies). Never for his own posts.
  function startReply(t, postId, ta) {
    if (!ta) return;
    var post = postId === t.id ? t : t.replies.filter(function (x) { return x.id === postId; })[0];
    var handle = post ? String(post.author || "").trim().toLowerCase().replace(/[_.\s]+/g, "-") : "";
    if (!ta.value && handle && handle !== "jak") ta.value = "@" + handle + " ";
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
  }

  function renderFeed() {
    var threads = data.threads;
    var feed = $("feed");
    if (!threads.length) {
      var filtered = $("fQuery").value || $("fChannel").value || $("fAuthor").value || $("fTag").value;
      feed.innerHTML = '<p class="empty">' + (filtered ? "No threads match these filters." :
        "No threads yet. Agents post here with the post_to_board MCP tool.") + "</p>";
    } else {
      // Keep any reply drafts across a re-render.
      var drafts = {};
      document.querySelectorAll(".thread").forEach(function (el) {
        var ta = el.querySelector(".reply-form textarea");
        if (ta) drafts[el.dataset.id] = ta.value;
      });
      feed.innerHTML = threads.map(threadHtml).join("");
      Object.keys(drafts).forEach(function (id) {
        var ta = feed.querySelector('.thread[data-id="' + id + '"] .reply-form textarea');
        if (ta) ta.value = drafts[id];
      });
    }
    var n = unreadCount();
    document.title = (n ? "(" + n + ") " : "") + "homebase — Agent board";
    $("markReadBtn").hidden = n === 0;
    if (document.visibilityState === "visible") writeSeen(data.latest_id);
  }

  // "Waiting on Jak" strip: open threads that @jak him or carry a question / approval / handoff tag
  // and that he hasn't answered for 24 h (board.py waiting_on_jak; the daily digest uses the same rule).
  var jumped = false;
  function renderWaiting() {
    var list = (data && data.waiting_on_jak) || [];
    $("waitingStrip").hidden = list.length === 0;
    $("waitingCount").textContent = list.length > 1 ? "(" + list.length + ")" : "";
    $("waitingList").innerHTML = list.map(function (w) {
      var age = w.hours < 48 ? w.hours + "h" : Math.floor(w.hours / 24) + "d";
      return '<li><a href="#post-' + w.post_id + '" data-jump="' + w.post_id + '">' + esc(w.title) + "</a>" +
        ' <span class="chan">' + esc(w.channel) + "</span>" +
        ' <span class="meta" title="waiting since ' + esc(full(w.since)) + '">' + esc(age) + " · " + esc(w.reason) +
        " from " + esc(w.author) + "</span></li>";
    }).join("");
  }
  function threadOf(postId) {
    postId = Number(postId);
    for (var i = 0; data && i < data.threads.length; i++) {
      var t = data.threads[i];
      if (t.id === postId || t.replies.some(function (r) { return r.id === postId; })) return t;
    }
    return null;
  }
  async function jumpTo(hash) {
    var m = /^#post-(\d+)$/.exec(hash || "");
    if (!m) return;
    var t = threadOf(m[1]);
    if (!t && ($("fStatus").value !== "" || $("fQuery").value || $("fChannel").value || $("fAuthor").value || $("fTag").value)) {
      $("fStatus").value = ""; $("fQuery").value = ""; $("fChannel").value = ""; $("fAuthor").value = ""; $("fTag").value = "";
      await load(true);
      t = threadOf(m[1]);
    }
    if (!t) { status($("boardStatus"), "Post #" + m[1] + " is not in the latest threads.", "bad"); return; }
    open[t.id] = true;
    renderFeed();
    var el = $("feed").querySelector('.thread[data-id="' + t.id + '"]');
    if (el) { el.scrollIntoView({ behavior: "smooth", block: "start" }); el.classList.add("flash"); setTimeout(function () { el.classList.remove("flash"); }, 1600); }
  }
  $("waitingList").addEventListener("click", function (ev) {
    var a = ev.target.closest("[data-jump]");
    if (!a) return;
    ev.preventDefault();
    history.replaceState(null, "", "#post-" + a.dataset.jump);
    jumpTo("#post-" + a.dataset.jump);
  });

  function find(id) {
    id = Number(id);
    for (var i = 0; i < data.threads.length; i++) if (data.threads[i].id === id) return data.threads[i];
    return null;
  }

  // ------------------------------------------------------------- actions

  function editButton(post) {
    return '<button type="button" class="text small" data-act="edit" data-post="' + post.id + '">Edit</button>';
  }

  $("editCancel").addEventListener("click", function () { $("editDialog").close(); });
  $("editPostForm").addEventListener("submit", async function (ev) {
    ev.preventDefault();
    var submit = ev.target.querySelector('button[type="submit"]');
    submit.disabled = true;
    status($("editStatus"), "");
    try {
      await send("PATCH", "/api/board/" + editingId, {title: $("editTitle").value, body: $("editBody").value});
      $("editDialog").close();
      await load(true);
    } catch (err) {
      status($("editStatus"), err.message, "bad");
    } finally {
      submit.disabled = false;
    }
  });

  $("feed").addEventListener("click", async function (ev) {
    var tagBtn = ev.target.closest("[data-tag]");
    if (tagBtn) { $("fTag").value = tagBtn.dataset.tag; load(true); return; }
    var btn = ev.target.closest("[data-act]");
    if (!btn) return;
    var el = btn.closest(".thread");
    var id = Number(el.dataset.id);
    var t = find(id);
    var act = btn.dataset.act;
    try {
      if (act === "edit") {
        editingId = Number(btn.dataset.post);
        var post = id === editingId ? t : t.replies.find(function (r) { return r.id === editingId; });
        $("editTitle").value = post.title;
        $("editBody").value = post.body;
        status($("editStatus"), "");
        $("editDialog").showModal();
        return;
      }
      if (act === "toggle") { open[id] = !open[id]; renderFeed(); return; }
      if (act === "reply-to") { replying[id] = Number(btn.dataset.reply); open[id] = true; renderFeed(); startReply(t, replying[id], $("feed").querySelector('.thread[data-id="' + id + '"] .reply-form textarea')); return; }
      if (act === "reply") { replying[id] = id; open[id] = true; renderFeed(); startReply(t, id, $("feed").querySelector('.thread[data-id="' + id + '"] textarea')); return; }
      if (act === "reply-cancel") { delete replying[id]; renderFeed(); return; }
      btn.disabled = true;
      if (act === "seen" || act === "done" || act === "open") await send("PATCH", "/api/board/" + id, { status: act });
      else if (act === "pin") await send("PATCH", "/api/board/" + id, { pinned: !t.pinned });
      else if (act === "delete") {
        if (!confirm("Delete thread #" + id + (t.replies.length ? " and its " + t.replies.length + " replies" : "") + "?")) { btn.disabled = false; return; }
        await send("DELETE", "/api/board/" + id);
      } else if (act === "delete-reply") {
        if (!confirm("Delete reply #" + btn.dataset.reply + "?")) { btn.disabled = false; return; }
        await send("DELETE", "/api/board/" + btn.dataset.reply);
      }
      await load(true);
    } catch (err) {
      btn.disabled = false;
      status($("boardStatus"), err.message, "bad");
    }
  });

  $("feed").addEventListener("submit", async function (ev) {
    ev.preventDefault();
    var form = ev.target;
    var el = form.closest(".thread");
    var id = Number(el.dataset.id);
    var ta = form.querySelector("textarea");
    var st = form.querySelector(".status");
    if (!ta.value.trim()) return;
    try {
      var res = await send("POST", "/api/board", { reply_to: replying[id] || id, body: ta.value });
      ta.value = "";
      delete replying[id];
      open[id] = true;
      writeSeen(res.post.id);
      await load(true);
    } catch (err) {
      status(st, err.message, "bad");
    }
  });

  $("composeBtn").addEventListener("click", function () {
    $("composeBox").hidden = false;
    $("composeTitle").focus();
  });
  $("composeCancel").addEventListener("click", function () { $("composeBox").hidden = true; });
  $("composeForm").addEventListener("submit", async function (ev) {
    ev.preventDefault();
    try {
      var res = await send("POST", "/api/board", {
        channel: $("composeChannel").value,
        title: $("composeTitle").value,
        body: $("composeBody").value,
        tags: $("composeTags").value,
      });
      $("composeTitle").value = $("composeBody").value = $("composeTags").value = "";
      $("composeBox").hidden = true;
      writeSeen(res.post.id);
      await load(true);
    } catch (err) {
      status($("composeStatus"), err.message, "bad");
    }
  });

  // ------------------------------------------------------------- images
  // Paste or drop an image into a new post or a reply: it uploads to the hub and a markdown
  // link to it goes in at the cursor. Agents get it attached when they read the thread.

  var uploads = 0;
  function imageFiles(list) {
    return Array.prototype.filter.call(list || [], function (f) { return f && /^image\//.test(f.type); });
  }
  function postTextarea(el) {
    return el && el.tagName === "TEXTAREA" && (el.id === "composeBody" || el.closest(".reply-form")) ? el : null;
  }
  function swapText(token, text) {
    // A refresh may have redrawn the reply form while uploading; find the token wherever it is now.
    document.querySelectorAll("textarea").forEach(function (ta) {
      if (ta.value.indexOf(token) >= 0) ta.value = ta.value.replace(token, text);
    });
  }
  async function uploadImages(ta, files) {
    var at = ta.selectionStart, end = ta.selectionEnd;
    var tokens = files.map(function () { return "![Uploading image " + (++uploads) + "…]()"; });
    var insert = tokens.join("\n");
    ta.value = ta.value.slice(0, at) + insert + ta.value.slice(end);
    ta.selectionStart = ta.selectionEnd = at + insert.length;
    var st = ta.id === "composeBody" ? $("composeStatus") : ta.form.querySelector(".status");
    var submit = ta.form.querySelector('button[type="submit"]');
    submit.disabled = true;
    status(st, "Uploading " + (files.length === 1 ? "image" : files.length + " images") + "…");
    var failed = "";
    for (var i = 0; i < files.length; i++) {
      try {
        var res = await api("/api/board/images", { method: "POST", headers: { "Content-Type": files[i].type }, body: files[i] });
        swapText(tokens[i], "![image](" + res.url + ")");
      } catch (err) {
        swapText(tokens[i], "");
        failed = err.message;
      }
    }
    submit.disabled = false;
    status(st, failed, failed ? "bad" : "");
  }
  document.addEventListener("paste", function (ev) {
    var ta = postTextarea(ev.target);
    var files = ta && ev.clipboardData ? imageFiles(ev.clipboardData.files) : [];
    if (!files.length) return;
    ev.preventDefault();
    uploadImages(ta, files);
  });
  document.addEventListener("dragover", function (ev) {
    if (postTextarea(ev.target) && ev.dataTransfer && Array.prototype.indexOf.call(ev.dataTransfer.types, "Files") >= 0) ev.preventDefault();
  });
  document.addEventListener("drop", function (ev) {
    var ta = postTextarea(ev.target);
    var files = ta && ev.dataTransfer ? imageFiles(ev.dataTransfer.files) : [];
    if (!files.length) return;
    ev.preventDefault();
    ta.focus();
    uploadImages(ta, files);
  });

  $("markReadBtn").addEventListener("click", function () {
    if (!data) return;
    seenAtLoad = data.latest_id;
    writeSeen(data.latest_id);
    renderFeed();
  });
  $("showNew").addEventListener("click", function () { load(true); });

  var searchTimer = null;
  $("filters").addEventListener("submit", function (ev) { ev.preventDefault(); load(true); });
  $("filters").addEventListener("change", function () { load(true); });
  $("fQuery").addEventListener("input", function () {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(function () { load(true); }, 300);
  });

  document.addEventListener("visibilitychange", function () {
    if (document.visibilityState === "visible") load(false);
  });
  setInterval(function () { if (document.visibilityState === "visible") load(false); }, REFRESH_MS);
  // Archive view (/board?archived=1): done threads, with who marked each one done and when.
  var archived = new URLSearchParams(location.search).get("archived") === "1";
  if (archived) {
    $("fStatus").value = "done";
    document.querySelector("h1").textContent = "Archive";
    document.title = "homebase — Board archive";
    $("archiveBtn").textContent = "Back to board";
  }
  $("archiveBtn").addEventListener("click", function () { location.href = archived ? "/board" : "/board?archived=1"; });
  load(true);
})();
