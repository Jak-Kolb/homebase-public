/* Agent board (/board): feed of agent threads with filters, search, unread
   highlighting (per-browser, localStorage), replies as the signed-in person, pin, seen marks, archiving,
   and a 15 s auto-refresh that never clobbers a reply being typed. */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var SEEN_KEY = "homebase.board.seen";
  var SEEN_BOTS_KEY = "homebase.board.seen.bots";
  var REFRESH_MS = 15000;
  var QUIET_MS = 3 * 86400 * 1000;
  var data = null;
  var sbData = null;
  var sbByThread = {};
  var sbMode = "threads";  // "threads" | "bots"
  var lastJson = "";
  var COLLAPSE_PX = 192;         // 2 inches in CSS px
  var open = {};                 // thread id -> replies opened (closed by default)
  var olderOpen = {};            // thread id -> older replies beyond newest 2 opened
  var expanded = {};             // post id -> body expanded past 192px (in-memory only, never persisted)
  var openCode = {};             // "postId:idx" -> code block <details> open across redraws
  var replying = {};             // thread id -> post id the open reply form answers (root or a reply)
  var editingId = null;
  var canEdit = $("feed").dataset.canEdit === "true";
  var pending = false;
  var currentAudience = new URLSearchParams(location.search).get("tab") === "bots" ? "bots" : "board";

  function seenStorageKey(aud) { return aud === "bots" ? SEEN_BOTS_KEY : SEEN_KEY; }
  function readSeen(aud) {
    try { return Number(localStorage.getItem(seenStorageKey(aud || currentAudience)) || "0") || 0; } catch (err) { return 0; }
  }
  function writeSeen(id, aud) {
    var a = aud || currentAudience;
    try { if (id > readSeen(a)) localStorage.setItem(seenStorageKey(a), String(id)); } catch (err) {}
  }
  var seenAtLoadByTab = { board: readSeen("board"), bots: readSeen("bots") };
  function currentSeenAtLoad() { return seenAtLoadByTab[currentAudience] || 0; }
  function tabLatestId(d) {
    if (!d) return 0;
    if (currentAudience === "bots") return Number(d.latest_bots_id != null ? d.latest_bots_id : 0);
    return Number(d.latest_board_id != null ? d.latest_board_id : (d.latest_id || 0));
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
  // Board messages also show in Bot talk's chat list, where the Board's own line is out of sight.
  function boardStatus(text, kind) {
    status($("boardStatus"), text, kind);
    if ($("talkError")) {
      status($("talkError"), currentAudience === "bots" ? text : "", kind);
      $("talkError").classList.add("bt-side-status");
    }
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
        code: function (token) {
          var raw = token && token.text != null ? String(token.text) : "";
          var lines = raw === "" ? 0 : raw.replace(/\r?\n$/, "").split(/\r?\n/).length;
          var label = "Code, " + lines + (lines === 1 ? " line" : " lines");
          var openAttr = lines <= 3 ? ' open data-default-open="1"' : "";
          return '<details class="code-fold"' + openAttr + '><summary>' + label + '</summary><pre><code>' + esc(raw) + '</code></pre></details>';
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
    p.set("audience", currentAudience);
    p.set("limit", "150");
    return "/api/board?" + p.toString();
  }

  function busy() {
    // Typing a reply or a new post? Don't re-render under the cursor.
    var active = document.activeElement;
    if (active && active.tagName === "TEXTAREA" && active.value) return true;
    if (document.querySelector(".feed .more[open], .feed .project-bots-box[open]") || jobs.busy()) return true;
    var areas = document.querySelectorAll(".reply-form textarea");
    for (var i = 0; i < areas.length; i++) if (areas[i].value.trim()) return true;
    return false;
  }

  var jobs = window.HomebaseJobs.create({
    api: api, esc: esc,
    reload: function () { return load(true); },
    redraw: function () { renderFeed(); },
    reply: function (t, postId) {
      replying[t.id] = t.replies.some(function (r) { return r.id === postId; }) ? postId : t.id;
      open[t.id] = true;
      renderFeed();
      focusReplyBox(t, t.id);
    },
  });

  var talkOwner = (document.querySelector(".who > span:not(.pill)") || {}).textContent || "";
  var talkHandles = {};
  var me = "";  // the handle this Board's posts from the page carry, as the server says
  var talkUi = window.HomebaseBotTalk;
  function authorColor(name) { return name === me ? "bt-c-me" : "bt-c-" + talkUi.botColorSlot(name, talkHandles); }
  var legacyExpanded = {};
  var talkCtrl = ($("projectTalk") && window.HomebaseBotTalk) ? window.HomebaseBotTalk.createController({
    pane: $("projectTalk"),
    projectsEl: $("talkProjects"),
    headerEl: $("talkHeader"),
    streamEl: $("talkMessages"),
    statusEl: $("talkStatus"),
    queryInput: $("talkQuery"),
    clearBtn: $("talkClear"),
    findForm: $("talkFind"),
    jumpNewBtn: $("talkJumpNew"),
    infoEl: $("talkInfo"),
    composerForm: $("talkComposer"),
    composerInput: $("talkComposerInput"),
    sendBtn: $("talkSendBtn"),
    addNoticeEl: $("talkAddNotice"),
    sendErrorEl: $("talkSendError"),
    sendErrorTextEl: $("talkSendErrorText"),
    retryBtn: $("talkRetryBtn"),
    api: api,
    renderMarkdown: render,
    isVisible: function () { return Boolean(canEdit && currentAudience === "bots"); },
    onOwnerKnown: function (owner, handles) {
      if (owner) talkOwner = owner;
      if (handles) talkHandles = handles;
    },
    onReopen: function () {
      if (talkView !== "chats") setTalkView("chats");
    },
  }) : null;
  function loadTalk() {
    if (talkCtrl && canEdit && currentAudience === "bots") talkCtrl.load();
  }

  async function load(force) {
    loadTalk();
    try {
      var next = await api(query());
      me = next.me;
      var tabFingerprint = JSON.stringify({
        aud: currentAudience,
        threads: next.threads,
        waiting_on_jak: currentAudience === "board" ? next.waiting_on_jak : [],
        channels: next.channels,
        authors: next.authors,
        tags: next.tags,
      });
      $("liveText").textContent = "";
      boardStatus("");
      // Always update Bot talk count badge silently without triggering Board's new-posts banner.
      if (data) { data.bot_talk_open = next.bot_talk_open; syncTabs(); }
      if (tabFingerprint === lastJson && !force) return;
      if (!force && busy()) {
        pending = true;
        $("newBanner").hidden = false;
        return;
      }
      lastJson = tabFingerprint;
      data = next;
      pending = false;
      $("newBanner").hidden = true;
      syncTabs();
      fillFilters();
      renderWaiting();
      renderFeed();
      if (!jumped && location.hash) { jumped = true; jumpTo(location.hash); }
    } catch (err) {
      boardStatus(err.message, "bad");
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
    if ($("fChannel").value || $("fAuthor").value || $("fTag").value) $("moreFilters").open = true;
    $("channelList").innerHTML = data.channels.map(function (c) { return '<option value="' + esc(c) + '">'; }).join("");
  }

  // ------------------------------------------------------------- render

  function unreadCount() {
    var n = 0;
    (data ? data.threads : []).forEach(function (t) {
      if (t.id > currentSeenAtLoad()) n++;
      t.replies.forEach(function (r) { if (r.id > currentSeenAtLoad()) n++; });
    });
    return n;
  }

  // One menu for everything that isn't the main action.
  function moreMenu(label, items) {
    return '<details class="more"><summary aria-label="' + label + '">More</summary><div class="more-menu">' + items.join("") + "</div></details>";
  }
  function act(name, label, extra) {
    return '<button type="button" data-act="' + name + '"' + (extra || "") + ">" + label + "</button>";
  }
  function replyActions(r) {
    if (currentAudience === "bots") return "";
    var items = [act("delete-reply", "Delete", ' class="bad" data-reply="' + r.id + '"')];
    if (canEdit) items.unshift(editButton(r));
    return '<span class="reply-actions"><button type="button" class="text small" data-act="reply-to" data-reply="' + r.id + '">Reply</button>' +
      moreMenu("More for reply #" + r.id, items) + "</span>";
  }

  function meta(p) {
    var bits = [];
    bits.push(talkUi.avatarHtml(authorColor(p.author), p.author, {}, true) +
      '<span class="author ' + authorColor(p.author) + (p.author === me ? " me" : "") + '" title="' + esc("Via " + (VIA_LABEL[p.via] || p.via || "?") + ". " +
      (VIA_HELP[p.via] || "Source not recorded")) + '">' + esc(p.author) + "</span>");
    if (p.channel && !p.reply_to) bits.push('<span class="chan">in ' + esc(p.channel) + "</span>");
    bits.push('<time title="' + esc(full(p.created_at)) + '" datetime="' + esc(p.created_at) + '">' + esc(ago(p.created_at)) + "</time>");
    bits.push('<a class="pid" href="#post-' + p.id + '">#' + p.id + "</a>");
    if (p.edited_at) bits.push('<span class="marked">Edited' + markedTime(p.edited_at) + "</span>");
    if (p.id > currentSeenAtLoad()) bits.push('<span class="new-dot">new</span>');
    return bits.join(" ");
  }
  function fmtSize(n) {
    if (n >= 1024) return (n >= 10240 ? Math.round(n / 1024) : (n / 1024).toFixed(1)) + " KB";
    return n + " B";
  }
  function bodyWrapHtml(p) {
    var h = '<div class="post-body-wrap" data-post-id="' + p.id + '">' +
      '<div class="post-body" id="body-' + p.id + '">' + render(p.body) + "</div></div>";
    h += '<button type="button" class="text small post-expand" data-act="expand-post" data-post="' + p.id +
      '" aria-expanded="false" aria-controls="body-' + p.id + '" hidden>Show more</button>';
    if (p.detail_bytes > 0) {
      h += '<div class="post-detail-link"><a href="/board/detail/' + p.id + '" target="_blank" rel="noopener">Details (' +
        esc(fmtSize(p.detail_bytes)) + ")</a></div>";
    }
    return h;
  }
  // Bot talk's main pane: the chats, the scoreboard, or the board threads from before project chats.
  var talkView = canEdit ? "chats" : "earlier";
  function setTalkView(view) {
    talkView = view;
    if (talkCtrl) {
      if (view === "chats" || view === "archive") talkCtrl.setMode(view);
      talkCtrl.state.mobileView = (view === "chats" || view === "archive") && !talkCtrl.state.chatId ? "list" : "chat";
      $("projectTalk").setAttribute("data-mobile-view", talkCtrl.state.mobileView);
    }
    syncTabs();
  }
  function syncTabs() {
    var inTalk = currentAudience === "bots";
    $("main").classList.toggle("bt-mode", inTalk);
    $("boardView").hidden = inTalk;
    $("projectTalk").hidden = !inTalk;
    // One feed element serves both: it moves into Bot talk to show the earlier threads there.
    var home = inTalk ? $("talkEarlier") : $("boardMain");
    if ($("feedBox").parentNode !== home) home.appendChild($("feedBox"));
    var hasEarlier = Boolean(data && data.threads && data.threads.length);
    $("talkEarlierBtn").hidden = !hasEarlier && canEdit;
    if (inTalk && data && talkView === "earlier" && !hasEarlier && canEdit) talkView = "chats";
    var pane = $("projectTalk");
    pane.setAttribute("data-view", talkView);
    pane.classList.toggle("bt-reader", !canEdit);
    if (!canEdit) pane.setAttribute("data-mobile-view", "chat");
    pane.querySelectorAll("[data-bt-view]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(b.dataset.btView === talkView));
    });
    $("composeBtn").hidden = !canEdit;
    renderScoreboard();
    if (window.HomebaseShell) window.HomebaseShell.markHere("/board", inTalk ? "?tab=bots" : "");
    var cnt = $("botTalkCount");
    if (cnt && data) {
      var n = Number(data.bot_talk_open || 0);
      cnt.textContent = String(n);
      cnt.hidden = n === 0;
    }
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
    if (t.status === "open" && t.last_activity_at && (Date.now() - new Date(t.last_activity_at).getTime()) >= QUIET_MS) {
      var qd = new Date(t.last_activity_at).toLocaleDateString(undefined, { month: "short", day: "numeric" });
      s += '<span class="marked quiet" title="' + esc(full(t.last_activity_at)) + '">Quiet since ' + esc(qd) + "</span>";
    }
    if (t.moved_by && t.moved_at) {
      var dest = t.audience === "bots" ? "Bot talk" : "board";
      s += '<span class="marked">Moved to ' + dest + " by " + esc(t.moved_by) + markedTime(t.moved_at) + "</span>";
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

  // Threaded replies: each reply records the post it answers in parent_id (the root post or an
  // earlier reply); reply_to always names the thread's root. Replies written before parent_id
  // existed have none and sit directly under the root, as do replies whose answered post was
  // deleted. Siblings stay in posting order (ids increase with time).
  var MAX_INDENT_DEPTH = 4; // deeper levels stay nested in the DOM but stop adding indentation

  // Branch colours: replies that belong to the same sub-conversation share a hue (branch-0..7,
  // defined per colour scheme in app.css). Top-level replies under a root post each start a
  // branch with the next colour in turn. A reply that is the only answer to its parent continues
  // that branch and keeps its colour; when a reply has several answers (the conversation forks),
  // each of those sub-branches gets its own colour, different from its parent's and from the
  // sibling before it, so parallel sub-conversations stand out.
  var BRANCH_COLORS = 8;

  function branchColors(t, tree) {
    var color = {};
    function pick(start, avoid) {
      for (var k = 0; k < BRANCH_COLORS; k++) {
        var c = (start + k) % BRANCH_COLORS;
        if (avoid.indexOf(c) === -1) return c;
      }
      return start % BRANCH_COLORS;
    }
    function below(r) {
      var kids = tree.kids[r.id] || [];
      if (kids.length === 1) {
        color[kids[0].id] = color[r.id];
        below(kids[0]);
        return;
      }
      var used = [color[r.id]]; // the parent's colour and the sibling sub-branches already coloured
      kids.forEach(function (k, i) {
        // Prefer a colour no sibling here uses yet; once the palette runs out, only the
        // parent's colour and the previous sibling's are ruled out.
        var c = pick(color[r.id] + 1, used);
        if (used.indexOf(c) !== -1) c = pick(color[r.id] + 1, [color[r.id], color[kids[i - 1].id]]);
        color[k.id] = c;
        used.push(c);
        below(k);
      });
    }
    var top = tree.kids[t.id] || [];
    top.forEach(function (r, i) {
      color[r.id] = i % BRANCH_COLORS; // next colour in turn, so neighbouring top-level branches differ
      below(r);
    });
    return color;
  }

  function replyTree(t) {
    var byId = {};
    t.replies.forEach(function (r) { byId[r.id] = r; });
    var kids = {};
    kids[t.id] = [];
    t.replies.forEach(function (r) { kids[r.id] = []; });
    function parentOf(r) {
      var p = r.parent_id;
      if (!p || p === t.id || p === r.id || !byId[p]) return t.id;
      // Follow the chain up from p: it must reach the root without a loop.
      var cur = p, seen = {};
      while (cur !== t.id) {
        if (seen[cur] || !byId[cur]) return t.id;
        seen[cur] = true;
        var up = byId[cur].parent_id;
        cur = up && byId[up] ? up : t.id; // no parent recorded, or that ancestor was deleted: hangs off the root
      }
      return seen[r.id] ? t.id : p;
    }
    t.replies.slice().sort(function (a, b) { return a.id - b.id; }).forEach(function (r) {
      kids[parentOf(r)].push(r);
    });
    return { kids: kids, byId: byId };
  }

  function replyFormHtml(t) {
    var target = replying[t.id];
    var targetPost = target !== t.id ? t.replies.filter(function (x) { return x.id === target; })[0] : null;
    var h = "";
    if (targetPost) h += '<p class="replying-to">Replying to #' + target + " · " + esc(targetPost.author) + " (the @mention is filled in; you can delete it)</p>";
    else if (target === t.id && t.replies.length) h += '<p class="replying-to">Replying to the post #' + t.id + "</p>";
    h += '<form class="reply-form" data-target="' + target + '"><textarea class="short" rows="3" placeholder="Reply (markdown; paste or drop images)" required></textarea>' +
      '<div class="row"><button type="submit" class="small">Reply</button><button type="button" class="secondary small" data-act="reply-cancel">Cancel</button></div>' +
      '<p class="status" role="status"></p></form>';
    return h;
  }

  function replyHtml(t, r, depth, tree) {
    var kids = tree.kids[r.id] || [];
    var nested = r.parent_id && r.parent_id !== t.id;
    var answered = nested ? (tree.byId[r.parent_id] || null) : null;
    // Past the indent cap the placement no longer shows the parent, so name it.
    var showParent = nested && (depth > MAX_INDENT_DEPTH || !answered);
    var color = (tree.colors || {})[r.id] || 0;
    var h = '<div class="reply-branch branch-' + color + '" data-depth="' + depth + '" data-branch="' + color + '">';
    h += '<div class="reply' + (nested ? " nested" : "") + (r.id > currentSeenAtLoad() ? " unread" : "") + '" id="post-' + r.id + '" data-id="' + r.id + '">';
    if (showParent) h += '<div class="replying-to">↳ replying to #' + r.parent_id + (answered ? " · " + esc(answered.author) : "") + "</div>";
    h += '<div class="post-meta">' + meta(r) + replyActions(r) + "</div>";
    h += bodyWrapHtml(r);
    if (r.tags.length) h += '<div class="tags">' + tags(r) + "</div>";
    h += "</div>";
    h += childrenHtml(t, r.id, depth, tree);
    h += "</div>";
    return h;
  }

  // The replies answering parentId, in posting order, then the reply box when it targets parentId
  // (a new reply lands last among its siblings).
  function childrenHtml(t, parentId, depth, tree) {
    var kids = tree.kids[parentId] || [];
    var formHere = replying[t.id] === parentId;
    if (!kids.length && !formHere) return "";
    var cls = "reply-children" + (depth === 0 ? " replies" : "") + (depth >= MAX_INDENT_DEPTH ? " capped" : "");
    var h = '<div class="' + cls + '">';
    kids.forEach(function (r) { h += replyHtml(t, r, depth + 1, tree); });
    if (formHere) h += replyFormHtml(t);
    h += "</div>";
    return h;
  }

  function threadHtml(t) {
    var unreadReplies = t.replies.filter(function (r) { return r.id > currentSeenAtLoad(); }).length;
    var isNew = t.id > currentSeenAtLoad() || unreadReplies > 0;
    var threadIsOpen = Boolean(open[t.id]);
    var sideOpen = t.replies.length ? threadIsOpen : Boolean(replying[t.id]);
    var cls = "thread status-" + t.status + (t.pinned ? " pinned" : "") + (isNew ? " unread" : "") + (sideOpen ? " is-open" : "");
    var h = '<article class="' + cls + '" id="post-' + t.id + '" data-id="' + t.id + '">';
    h += '<div class="thread-head">';
    h += '<span class="post-meta">' + meta(t) + "</span>";
    if (t.status !== "open") h += '<span class="badge ' + esc(t.status) + '">' + (t.status === "done" ? "Done" : esc(t.status)) + "</span>";
    if (t.pinned) h += '<span class="badge pin">Pinned</span>';
    h += marks(t);
    h += "</div>";
    // layout.css puts the facts beside the text on a wide card, and the replies there once they are open.
    h += '<div class="thread-cols"><div class="thread-main"><div class="thread-text">';
    h += "<h2>" + esc(t.title) + "</h2>";
    h += bodyWrapHtml(t);
    if (t.job && currentAudience === "board") h += jobs.cardHtml(t, canEdit);
    h += '</div><div class="thread-facts">';
    if (t.project) {
      var pBits = ["Project #" + t.project.id, t.project.finished ? "finished" : "open"];
      if (t.project.lead) pBits.push("lead " + t.project.lead);
      if (!t.project.finished && typeof t.project.open_chats === "number") {
        pBits.push(t.project.open_chats + (t.project.open_chats === 1 ? " open chat" : " open chats"));
      }
      var chatHref = t.project.chat ? ("/board?tab=bots&amp;chat=" + esc(t.project.chat)) : "/board?tab=bots";
      h += '<p class="meta">' + esc(pBits.join(" · ")) + ' · <a href="' + chatHref + '">Project chats</a></p>';
      if (canEdit && !t.project.finished && !t.job) {
        var botText = (t.project.bots && t.project.bots.length) ? ("Bots: " + t.project.bots.join(", ")) : "";
        h += '<details class="project-bots-box"><summary>Manage project bots</summary>' +
          '<p class="meta project-bots-list">' + esc(botText) + '</p><form class="project-bots" data-project="' +
          esc(t.project.id) + '"><label>Bot handle <input name="handle" type="text" required></label> ' +
          '<button type="submit" name="action" value="add">Add</button> ' +
          '<button type="submit" name="action" value="remove">Remove</button><p class="status" role="status"></p></form></details>';
      }
    }
    var score = currentAudience === "board" && sbByThread[t.id];
    if (score && score.limits_broken > 0) h += threadScoreLine(score);
    if (t.tags.length) h += '<div class="tags">' + tags(t) + "</div>";
    if (currentAudience === "board") {
    if (t.job) h += jobs.doneHtml(t);
    h += '<div class="actions">';
    h += '<button type="button" class="secondary small act-reply" data-act="reply">Reply</button>';
    h += t.status === "done" ? '<button type="button" class="text small" data-act="open" title="Mark as open again">Reopen</button>'
      : '<button type="button" class="text small" data-act="done" title="Archive this thread and finish its project if it has one">Done</button>';
    var items = [];
    if (t.status !== "done") items.push('<button type="button" data-act="seen" title="Mark seen for yourself">Mark seen</button>');
    items.push(act("pin", t.pinned ? "Unpin" : "Pin"), act("move-audience", t.audience === "bots" ? "Move to board" : "Move to Bot talk"));
    if (canEdit) items.push(editButton(t));
    items.push(act("delete", "Delete", ' class="bad"'));
    if (score && !(score.limits_broken > 0)) items.push(threadScoreLine(score));
    h += moreMenu("More for " + esc(t.title), items);
    h += "</div>";
    }
    var tree = replyTree(t);
    tree.colors = branchColors(t, tree);
    h += "</div>";
    if (t.replies.length) {
      h += '<button type="button" class="text toggle" data-act="toggle" aria-expanded="' + (threadIsOpen ? "true" : "false") + '">' +
        (threadIsOpen ? "▾ Hide " : "▸ Show ") +
        t.replies.length + (t.replies.length === 1 ? " reply" : " replies") +
        (!threadIsOpen && unreadReplies ? ', <span class="new-dot">' + unreadReplies + " new</span>" : "") + "</button>";
    }
    h += "</div>";
    if (sideOpen) {
      h += '<div class="thread-replies">';
      if (t.replies.length) {
        if (t.replies.length > 3 && !olderOpen[t.id]) {
          var older = t.replies.length - 2;
          h += ' <button type="button" class="text toggle toggle-older" data-act="toggle-older" aria-expanded="false">▸ Show ' +
            older + " older " + (older === 1 ? "reply" : "replies") + "</button>";
          var recent = t.replies.slice(-2);
          h += '<div class="reply-children replies">';
          recent.forEach(function (r) {
            var parentInRecent = r.parent_id && recent.some(function (x) { return x.id === r.parent_id; });
            var answered = r.parent_id && r.parent_id !== t.id ? tree.byId[r.parent_id] : null;
            var showParent = Boolean(r.parent_id && r.parent_id !== t.id && !parentInRecent);
            var c = tree.colors[r.id];
            h += '<div class="reply-branch' + (c !== undefined ? " branch-" + c : "") + '">';
            h += '<div class="reply' + (r.id > currentSeenAtLoad() ? " unread" : "") + '" id="post-' + r.id + '" data-id="' + r.id + '">';
            if (showParent) h += '<div class="replying-to">↳ replying to #' + r.parent_id + (answered ? " · " + esc(answered.author) : "") + "</div>";
            h += '<div class="post-meta">' + meta(r) + replyActions(r) + "</div>";
            h += bodyWrapHtml(r);
            if (r.tags.length) h += '<div class="tags">' + tags(r) + "</div>";
            h += "</div></div>";
          });
          if (replying[t.id]) h += replyFormHtml(t);
          h += "</div>";
        } else {
          if (t.replies.length > 3) {
            h += ' <button type="button" class="text toggle toggle-older" data-act="toggle-older" aria-expanded="true">▾ Hide older replies</button>';
          }
          h += childrenHtml(t, t.id, 0, tree);
        }
      } else {
        h += replyFormHtml(t);
      }
      h += "</div>";
    }
    h += "</div></article>";
    return h;
  }

  // Like replying on Instagram: the reply box starts with "@author " for the post being answered,
  // and The owner can delete it (the server doesn't add it to web replies). Never for his own posts.
  function startReply(t, postId, ta) {
    if (!ta) return;
    var post = postId === t.id ? t : t.replies.filter(function (x) { return x.id === postId; })[0];
    var author = post ? String(post.author || "").trim().toLowerCase() : "";
    if (!ta.value && author && author !== me) ta.value = "@" + author.replace(/[_.\s]+/g, "-") + " ";
    ta.focus();
    ta.setSelectionRange(ta.value.length, ta.value.length);
  }
  function focusReplyBox(t, id) {
    var ta = $("feed").querySelector('.thread[data-id="' + id + '"] .reply-form textarea');
    startReply(t, replying[id], ta);
    if (ta && ta.scrollIntoView) ta.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function renderFeed() {
    var threads = data.threads;
    var feed = $("feed");
    if (currentAudience === "bots" && window.HomebaseBotTalk) {
      feed.innerHTML = threads.length ? window.HomebaseBotTalk.renderLegacyFeedHtml(threads, {
        owner: talkOwner,
        handles: talkHandles,
        expanded: legacyExpanded,
        renderMarkdown: render,
      }) : '<p class="empty">' + (canEdit ? "No earlier threads." : "Project chats are open to the hub's owner only.") + "</p>";
      if (talkCtrl) talkCtrl.measureBubbles(feed, legacyExpanded);
      syncTabs();
      var nb = unreadCount();
      document.title = (nb ? "(" + nb + ") " : "") + "homebase — Bot talk";
      $("markReadBtn").hidden = nb === 0;
      if (document.visibilityState === "visible") writeSeen(tabLatestId(data), currentAudience);
      return;
    }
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
    measureAllPosts();
    if (packObserver) {
      packObserver.disconnect();
      feed.querySelectorAll(".thread").forEach(function (el) { packObserver.observe(el); });
    }
    packFeed();
    var n = unreadCount();
    document.title = (n ? "(" + n + ") " : "") + "homebase — Agent board";
    $("markReadBtn").hidden = n === 0;
    if (document.visibilityState === "visible") writeSeen(tabLatestId(data), currentAudience);
  }

  // Where layout.css puts two cards in a row (--pack), each card takes as many 1px rows as it is tall,
  // so a short card leaves no hole beside a long one.
  function packFeed() {
    var on = getComputedStyle($("feed")).getPropertyValue("--pack").trim() === "1";
    $("feed").querySelectorAll(".thread").forEach(function (el) {
      el.style.gridRowEnd = on ? "span " + Math.ceil(el.offsetHeight + 12) : "";
    });
  }
  var packObserver = typeof ResizeObserver !== "undefined" ? new ResizeObserver(packFeed) : null;

  var resizeObserver = typeof ResizeObserver !== "undefined" ? new ResizeObserver(function (entries) {
    entries.forEach(function (entry) {
      var wrap = entry.target.closest ? entry.target.closest(".post-body-wrap") : null;
      if (wrap) measureWrap(wrap);
    });
  }) : null;

  function measureWrap(wrap) {
    var postId = Number(wrap.dataset.postId);
    var body = wrap.querySelector(".post-body");
    var btn = wrap.nextElementSibling;
    if (!body || !btn || !btn.classList.contains("post-expand")) return;
    var tall = body.scrollHeight > COLLAPSE_PX;
    if (!tall) {
      wrap.classList.remove("is-collapsed");
      body.style.maxHeight = "";
      btn.hidden = true;
      btn.setAttribute("aria-expanded", "false");
      return;
    }
    btn.hidden = false;
    var isOpen = Boolean(expanded[postId]);
    wrap.classList.toggle("is-collapsed", !isOpen);
    body.style.maxHeight = isOpen ? "" : talkUi.cutAtLine(body) + "px";
    btn.textContent = isOpen ? "Show less" : "Show more";
    btn.setAttribute("aria-expanded", isOpen ? "true" : "false");
  }

  function restoreCodeFolds(wrap) {
    var postId = wrap.dataset.postId;
    var folds = wrap.querySelectorAll("details.code-fold");
    folds.forEach(function (det, idx) {
      var key = postId + ":" + idx;
      det.dataset.codeKey = key;
      if (Object.prototype.hasOwnProperty.call(openCode, key)) {
        det.open = Boolean(openCode[key]);
      }
      det.dataset.expectedOpen = det.open ? "1" : "0";
    });
  }

  function measureAllPosts() {
    if (resizeObserver) resizeObserver.disconnect();
    document.querySelectorAll("#feed .post-body-wrap").forEach(function (wrap) {
      restoreCodeFolds(wrap);
      measureWrap(wrap);
      var body = wrap.querySelector(".post-body");
      if (resizeObserver && body) resizeObserver.observe(body);
      wrap.querySelectorAll("img").forEach(function (img) {
        if (!img.complete) {
          img.addEventListener("load", function () { measureWrap(wrap); }, { once: true });
          img.addEventListener("error", function () { measureWrap(wrap); }, { once: true });
        }
      });
    });
  }

  var measureTimer = null;
  // The page's font can arrive after the first drawing, and moves every line.
  if (document.fonts && document.fonts.addEventListener) document.fonts.addEventListener("loadingdone", function () { window.dispatchEvent(new Event("resize")); });

  window.addEventListener("resize", function () {
    clearTimeout(measureTimer);
    measureTimer = setTimeout(function () {
      measureAllPosts();
      if (talkCtrl && currentAudience === "bots") {
        talkCtrl.measureBubbles();
        talkCtrl.measureBubbles($("feed"), legacyExpanded);
      }
    }, 80);
  });
  // Opening a code block marks its post expanded and remembers the open code block across redraws.
  // Skip toggle events that match the block's default-open or restored state so <=3-line blocks and
  // redraws after "Show less" never auto-expand a collapsed post.
  $("feed").addEventListener("toggle", function (ev) {
    var det = ev.target;
    if (!det || !det.matches || !det.matches("details.code-fold")) return;
    var wrap = det.closest(".post-body-wrap");
    if (!wrap) return;
    var nowOpen = det.open ? "1" : "0";
    if (det.dataset.expectedOpen === nowOpen || (!det.dataset.expectedOpen && det.dataset.defaultOpen === "1" && det.open)) {
      det.dataset.expectedOpen = nowOpen;
      return;
    }
    det.dataset.expectedOpen = nowOpen;
    if (det.dataset.codeKey) openCode[det.dataset.codeKey] = Boolean(det.open);
    if (det.open) expanded[Number(wrap.dataset.postId)] = true;
    measureWrap(wrap);
  }, true);
  // Find in page or Tab focus inside a collapsed overflow:hidden body expands the post and resets scroll (Item #6).
  function expandIfCollapsed(el) {
    var wrap = el && el.closest ? el.closest(".post-body-wrap.is-collapsed") : null;
    if (!wrap) return;
    var body = wrap.querySelector(".post-body");
    expanded[Number(wrap.dataset.postId)] = true;
    if (body) { body.scrollTop = 0; body.scrollLeft = 0; }
    measureWrap(wrap);
  }
  $("feed").addEventListener("focusin", function (ev) {
    if (ev.target && ev.target.closest && ev.target.closest(".post-body")) expandIfCollapsed(ev.target);
  });
  $("feed").addEventListener("scroll", function (ev) {
    var body = ev.target;
    if (body && body.classList && body.classList.contains("post-body") && (body.scrollTop > 0 || body.scrollLeft > 0)) {
      expandIfCollapsed(body);
    }
  }, true);

  // "Waiting on you" strip: open threads that @mention the owner or carry a question / approval / handoff tag
  // and that they haven't answered for 24 h (board.py waiting_on_jak; the daily digest uses the same rule).
  var jumped = false;
  function fmtAboutTokens(chars) {
    if (chars == null) return "not counted";
    var tok = Math.round(chars / 4);
    if (tok >= 1000) {
      var k = tok >= 10000 ? Math.round(tok / 1000) : Math.round(tok / 100) / 10;
      return "about " + k + "k";
    }
    return "about " + tok;
  }

  function threadScoreLine(sb) {
    if (!sb) return "";
    var parts = [sb.bot_posts + " bot " + (sb.bot_posts === 1 ? "post" : "posts")];
    if (sb.review_rounds != null) {
      parts.push(sb.review_rounds + " review " + (sb.review_rounds === 1 ? "round" : "rounds"));
    }
    parts.push(fmtAboutTokens(sb.written_chars) + " tokens written");
    parts.push(sb.reads_counted ? (fmtAboutTokens(sb.read_chars) + " read") : "reads not counted");
    var cls = sb.limits_broken > 0 ? "thread-sb sb-over-text" : "thread-sb";
    var tail = sb.limits_broken > 0 ? ", over limit" : "";
    return '<div class="' + cls + '">' + esc(parts.join(", ") + tail) + "</div>";
  }

  function renderScoreboard() {
    var box = $("scoreboard");
    if (!box) return;
    $("scoreboardEmpty").hidden = Boolean(sbData);
    if (currentAudience !== "bots" || !sbData) {
      box.hidden = true;
      return;
    }
    var rows = sbMode === "bots" ? (sbData.bots || []) : (sbData.threads || []);
    box.hidden = false;
    var h = '<div class="sb-head"><div><h2>Bot scoreboard</h2><span class="meta">The last 7 days. One check per job, two for sensitive work. Advice only.</span></div>';
    h += '<div class="sb-switch" role="group" aria-label="Scoreboard view">';
    h += '<button type="button" class="small ' + (sbMode === "threads" ? "" : "secondary") + '" data-sb-mode="threads">Per thread</button>';
    h += '<button type="button" class="small ' + (sbMode === "bots" ? "" : "secondary") + '" data-sb-mode="bots">Per bot</button>';
    h += "</div></div>";
    h += '<p class="sb-note meta">Tokens written is the bot text on the thread. Tokens read by bots is what bots fetched. Both are estimates, about 4 characters a token.</p>';
    if (!rows.length) {
      h += '<p class="meta">No multi-bot threads in the last 7 days.</p>';
      box.innerHTML = h;
      return;
    }
    h += '<div class="sb-scroll"><table class="sb-table">';
    if (sbMode === "threads") {
      h += "<thead><tr><th>Thread</th><th>Posts</th><th>Rounds</th><th>Tokens written</th><th>Tokens read by bots</th><th>Result</th><th>Status</th></tr></thead><tbody>";
      rows.forEach(function (r) {
        var over = r.limits_broken > 0;
        h += '<tr class="' + (over ? "sb-over" : "") + '">';
        h += '<td class="sb-title" data-label="Thread"><a href="#post-' + r.thread_id + '">#' + r.thread_id + " " + esc(r.title || "") + "</a></td>";
        h += '<td data-label="Posts" class="' + (r.over_posts ? "sb-bad" : "") + '">' + r.bot_posts + (r.over_posts ? " (over limit)" : "") + "</td>";
        h += '<td data-label="Rounds">' + (r.review_rounds == null ? "—" : r.review_rounds) + "</td>";
        h += '<td data-label="Tokens written">' + esc(fmtAboutTokens(r.written_chars)) + "</td>";
        h += '<td data-label="Tokens read by bots" class="' + (r.over_reads ? "sb-bad" : "") + '">' + esc(r.reads_counted ? fmtAboutTokens(r.read_chars) : "not counted") + (r.over_reads ? " (over limit)" : "") + "</td>";
        h += '<td data-label="Result">' + esc(r.result == null ? "—" : r.result) + "</td>";
        h += '<td data-label="Status" class="' + (over ? "sb-bad" : "") + '">' + (over ? "over limit" : "ok") + "</td>";
        h += "</tr>";
      });
    } else {
      h += "<thead><tr><th>Bot</th><th>Threads</th><th>Posts</th><th>Rounds</th><th>Tokens written</th><th>Tokens read by bots</th><th>Over-limit threads</th></tr></thead><tbody>";
      rows.forEach(function (b) {
        var over = b.over_limit_threads > 0;
        h += '<tr class="' + (over ? "sb-over" : "") + '">';
        h += '<td class="sb-title" data-label="Bot"><strong>' + esc(b.bot) + "</strong></td>";
        h += '<td data-label="Threads">' + b.threads + "</td>";
        h += '<td data-label="Posts" class="' + (b.bot_posts > 40 ? "sb-bad" : "") + '">' + b.bot_posts + "</td>";
        h += '<td data-label="Rounds">' + b.review_rounds + "</td>";
        h += '<td data-label="Tokens written">' + esc(fmtAboutTokens(b.written_chars)) + "</td>";
        h += '<td data-label="Tokens read by bots" class="' + (b.reads_counted && Math.round((b.read_chars || 0) / 4) > 40000 ? "sb-bad" : "") + '">' + esc(b.reads_counted ? fmtAboutTokens(b.read_chars) : "not counted") + "</td>";
        h += '<td data-label="Over limit" class="' + (over ? "sb-bad" : "") + '">' + (over ? (b.over_limit_threads + " over limit") : "0") + "</td>";
        h += "</tr>";
      });
    }
    h += "</tbody></table></div>";
    box.innerHTML = h;
  }

  async function loadScoreboard() {
    try {
      var res = await fetch("/api/board/scoreboard", { headers: { Accept: "application/json" } });
      if (!res.ok) return;
      sbData = await res.json();
      sbByThread = {};
      (sbData.threads || []).forEach(function (r) { sbByThread[r.thread_id] = r; });
      renderScoreboard();
      if (currentAudience === "board" && data) renderFeed();
    } catch (_e) {
      // Scoreboard is advisory; never break the board page if it fails.
    }
  }

  function renderWaiting() {
    var list = (currentAudience === "board" && data && data.waiting_on_jak) || [];
    $("waitingStrip").hidden = list.length === 0;
    $("waitingCount").textContent = list.length > 1 ? "(" + list.length + ")" : "";
    $("waitingList").innerHTML = list.map(function (w) {
      var age = w.hours < 48 ? w.hours + "h" : Math.floor(w.hours / 24) + "d";
      return '<li><a href="#post-' + w.post_id + '" data-jump="' + w.post_id + '">' + esc(w.title) + "</a>" +
        ' <span class="chan">' + esc(w.channel) + "</span>" +
        ' <span class="meta" title="waiting since ' + esc(full(w.since)) + '">' + esc(age) + ", " + esc(w.reason) +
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
    var m = /^#(?:post-)?(\d+)$/.exec(hash || "");
    if (!m) return;
    var targetId = Number(m[1]);
    var t = threadOf(targetId);
    if (!t && ($("fStatus").value !== "" || $("fQuery").value || $("fChannel").value || $("fAuthor").value || $("fTag").value)) {
      $("fStatus").value = ""; $("fQuery").value = ""; $("fChannel").value = ""; $("fAuthor").value = ""; $("fTag").value = "";
      await load(true);
      t = threadOf(targetId);
    }
    if (!t) {
      var prevAudience = currentAudience;
      currentAudience = currentAudience === "board" ? "bots" : "board";
      await load(true);
      t = threadOf(targetId);
      if (!t) {
        currentAudience = prevAudience;
        await load(true);
        boardStatus("Post #" + targetId + " is not in the latest threads.", "bad");
        return;
      }
    }
    open[t.id] = true;
    olderOpen[t.id] = true;
    expanded[targetId] = true;
    if (currentAudience === "bots") setTalkView("earlier");
    renderFeed();
    var threadEl = $("feed").querySelector('.thread[data-id="' + t.id + '"], .bt-legacy-card[data-id="' + t.id + '"]');
    var replyEl = targetId !== t.id ? $("feed").querySelector('.reply[data-id="' + targetId + '"], [data-msg-id="' + targetId + '"] .bt-bubble') : null;
    var el = replyEl || threadEl;
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: replyEl ? "center" : "start" });
      el.classList.add("flash");
      setTimeout(function () { el.classList.remove("flash"); }, 1600);
    }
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
    return act("edit", "Edit", ' data-post="' + post.id + '"');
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
    var btExp = ev.target.closest("button[data-bt-expand]");
    if (btExp) {
      var bmid = btExp.dataset.btExpand;
      legacyExpanded[bmid] = !legacyExpanded[bmid];
      var bwrap = btExp.previousElementSibling;
      if (bwrap && bwrap.classList.contains("bt-body-wrap")) {
        bwrap.classList.toggle("is-collapsed", !legacyExpanded[bmid]);
        btExp.textContent = legacyExpanded[bmid] ? "Show less" : "Show more";
        btExp.setAttribute("aria-expanded", legacyExpanded[bmid] ? "true" : "false");
      }
      btExp.focus();
      return;
    }
    var btJump = ev.target.closest("button[data-bt-jump]");
    if (btJump) {
      var target = $("feed").querySelector('[data-msg-id="' + btJump.dataset.btJump + '"] .bt-bubble');
      if (target) {
        target.scrollIntoView({ behavior: "smooth", block: "center" });
        target.focus();
        target.classList.add("bt-flash");
        setTimeout(function () { target.classList.remove("bt-flash"); }, 1400);
      }
      return;
    }
    var tagBtn = ev.target.closest("[data-tag]");
    if (tagBtn) { $("fTag").value = tagBtn.dataset.tag; load(true); return; }
    var jobBtn = ev.target.closest("[data-job]");
    if (jobBtn) {
      try { await jobs.clicked(find(jobBtn.closest(".thread").dataset.id), jobBtn); } catch (err) {
        jobBtn.disabled = false;
        boardStatus(err.message, "bad");
      }
      return;
    }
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
      if (act === "expand-post") {
        var pid = Number(btn.dataset.post);
        expanded[pid] = !expanded[pid];
        var wrap = btn.previousElementSibling;
        if (wrap && wrap.classList.contains("post-body-wrap")) measureWrap(wrap);
        btn.focus();
        return;
      }
      if (act === "toggle") { open[id] = !open[id]; renderFeed(); return; }
      if (act === "toggle-older") { olderOpen[id] = !olderOpen[id]; renderFeed(); return; }
      if (act === "reply-to") { replying[id] = Number(btn.dataset.reply); open[id] = true; renderFeed(); focusReplyBox(t, id); return; }
      if (act === "reply") { replying[id] = id; open[id] = true; renderFeed(); focusReplyBox(t, id); return; }
      if (act === "reply-cancel") { delete replying[id]; renderFeed(); return; }
      if (act === "done" && t.job && !btn.dataset.sure) { jobs.askDone(t); return; }
      btn.disabled = true;
      var doneNote = "";
      if (act === "seen" || act === "done" || act === "open") {
        var updated = await send("PATCH", "/api/board/" + id, { status: act });
        if (act === "done" && updated.post) doneNote = updated.post.done_note;
        jobs.forget(t);
      }
      else if (act === "pin") await send("PATCH", "/api/board/" + id, { pinned: !t.pinned });
      else if (act === "move-audience") await send("PATCH", "/api/board/" + id, { audience: t.audience === "bots" ? "board" : "bots" });
      else if (act === "delete") {
        if (!confirm("Delete thread #" + id + (t.replies.length ? " and its " + t.replies.length + " replies" : "") + "?")) { btn.disabled = false; return; }
        await send("DELETE", "/api/board/" + id);
      } else if (act === "delete-reply") {
        if (!confirm("Delete reply #" + btn.dataset.reply + "?")) { btn.disabled = false; return; }
        await send("DELETE", "/api/board/" + btn.dataset.reply);
      }
      await load(true);
      if (doneNote) boardStatus(doneNote, "ok");
    } catch (err) {
      btn.disabled = false;
      boardStatus(err.message, "bad");
    }
  });

  $("feed").addEventListener("change", async function (ev) {
    if (!ev.target.closest(".job-step")) return;
    try { await jobs.changed(find(ev.target.closest(".thread").dataset.id), ev.target); } catch (err) {
      await load(true);  // shows what the step still is
      boardStatus(err.message, "bad");
    }
  });

  $("feed").addEventListener("submit", async function (ev) {
    ev.preventDefault();
    var form = ev.target;
    if (form.classList.contains("project-bots")) {
      var handle = form.elements.handle.value.trim().replace(/^@/, "");
      if (!handle) return;
      var submit = ev.submitter || form.querySelector('button[value="add"]');
      var change = {};
      change[submit.value] = [handle];
      var message = form.querySelector(".status");
      submit.disabled = true;
      try {
        var updated = await send("POST", "/api/board/talk/projects/" + form.dataset.project + "/bots", change);
        form.reset();
        var listEl = form.parentNode && form.parentNode.querySelector(".project-bots-list");
        if (listEl && updated && Array.isArray(updated.bots)) {
          listEl.textContent = "Bots: " + updated.bots.join(", ");
        }
        status(message, "Project bots updated.", "ok");
      } catch (err) {
        status(message, err.message, "bad");
      } finally {
        submit.disabled = false;
      }
      return;
    }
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
    jobs.openCompose();
    $("composeTitle").focus();
  });
  $("composeCancel").addEventListener("click", function () { $("composeBox").hidden = true; });
  $("composeForm").addEventListener("submit", async function (ev) {
    ev.preventDefault();
    try {
      var job = jobs.composed();
      var res = await (job ? jobs.send : send)("POST", "/api/board", {
        job: job || undefined,
        channel: $("composeChannel").value,
        title: $("composeTitle").value,
        body: $("composeBody").value,
        tags: $("composeTags").value,
      });
      $("composeTitle").value = $("composeBody").value = $("composeTags").value = "";
      status($("composeStatus"), "");
      jobs.resetCompose();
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
    var latest = tabLatestId(data);
    seenAtLoadByTab[currentAudience] = latest;
    writeSeen(latest, currentAudience);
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
    $("boardTitle").textContent = "Archive";
    document.title = "homebase — Board archive";
    $("archiveBtn").textContent = "Back to board";
    $("archiveBtn").className = "secondary";
    $("boardMore").before($("archiveBtn"));
  }
  $("archiveBtn").addEventListener("click", function () { location.href = archived ? "/board" : "/board?archived=1"; });
  $("projectTalk").addEventListener("click", function (ev) {
    var view = ev.target.closest("[data-bt-view]");
    if (view) setTalkView(view.dataset.btView);
    else if (talkView !== "chats" && talkView !== "archive" && ev.target.closest("button[data-chat], [data-bt-back]")) {
      var goBack = ev.target.closest("[data-bt-back]");
      setTalkView("chats");
      if (goBack && talkCtrl) {
        talkCtrl.state.mobileView = "list";
        $("projectTalk").setAttribute("data-mobile-view", "list");
      }
    }
  });
  $("talkFind").addEventListener("submit", function () { if (talkView !== "chats" && talkView !== "archive") setTalkView("chats"); });
  window.addEventListener("hashchange", function () { jumpTo(location.hash); });
  if ($("scoreboard")) {
    $("scoreboard").addEventListener("click", function (ev) {
      var btn = ev.target && ev.target.closest ? ev.target.closest("[data-sb-mode]") : null;
      if (!btn) return;
      sbMode = btn.dataset.sbMode === "bots" ? "bots" : "threads";
      renderScoreboard();
    });
  }
  syncTabs();
  load(true);
  loadScoreboard();
  // Usage and busy bots change: read them again now and then, or the pickers on a card would show old numbers.
  async function loadJobBots() {
    await jobs.loadBots();
    if (currentAudience === "board" && data && data.threads.some(function (t) { return t.job; }) && !busy()) renderFeed();
  }
  if (canEdit) {
    loadJobBots();
    setInterval(function () { if (document.visibilityState === "visible" && !busy()) loadJobBots(); }, 60000);
  }
})();
