/* Bot talk: iMessage-style group chat UI. It writes two things: the owner's messages and which ones they were shown.
   Exports pure helpers + DOM controller on window.HomebaseBotTalk (and module.exports for Node tests). */
(function (root) {
  "use strict";

  var PALETTE_SIZE = 12;
  var TIME_SEP_GAP_MS = 3 * 60 * 60 * 1000;  // a centered time line after 3 quiet hours, and on a new day
  var COLLAPSE_PX = 192;
  var COLLAPSE_CHARS = 360;
  var COLLAPSE_LINES = 7;

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function canonicalHandle(name, handles) {
    var raw = String(name == null ? "" : name).trim().replace(/^@+/, "");
    if (!raw) return "unknown";
    if (handles && Object.prototype.hasOwnProperty.call(handles, raw) && handles[raw]) {
      return String(handles[raw]).trim();
    }
    return raw;
  }

  function normalizedKey(name, handles) {
    return canonicalHandle(name, handles).toLowerCase();
  }

  function fnv1a(str) {
    var h = 2166136261;
    for (var i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 16777619) >>> 0;
    }
    return h >>> 0;
  }

  function botColorSlot(name, handles) {
    return fnv1a(normalizedKey(name, handles)) % PALETTE_SIZE;
  }

  function botInitials(name, handles) {
    var label = canonicalHandle(name, handles);
    var parts = label.split(/[-_\s.]+/).filter(Boolean);
    if (parts.length >= 2) {
      return (parts[0].charAt(0) + parts[1].charAt(0)).toUpperCase();
    }
    var clean = label.replace(/[^a-zA-Z0-9]/g, "");
    if (!clean) return "?";
    return clean.slice(0, 2).toUpperCase();
  }

  // A bot's photo (bot_photos.py) over its initials, which show for the owner and while a photo can't load.
  function avatarHtml(slotClass, name, handles, hidden) {
    var photo = slotClass === "bt-c-me" ? "" : '<img src="/bots/photo/' + encodeURIComponent(canonicalHandle(name, handles)) + '" alt="" decoding="async">';
    return '<span class="bt-av ' + slotClass + '"' + (hidden ? ' aria-hidden="true"' : "") + '><span class="bt-ini">' + esc(botInitials(name, handles)) +
      "</span>" + photo + "</span>";
  }

  function isOwnerAuthor(author, owner, handles) {
    if (!owner) return false;
    return normalizedKey(author, handles) === normalizedKey(owner, handles);
  }

  function parseMs(iso) {
    if (!iso) return NaN;
    var t = new Date(iso).getTime();
    return isNaN(t) ? NaN : t;
  }

  function dayKey(ms) {
    if (isNaN(ms)) return "";
    var d = new Date(ms);
    return d.getFullYear() + "-" + d.getMonth() + "-" + d.getDate();
  }

  function formatClock(ms) {
    if (isNaN(ms)) return "";
    try {
      return new Date(ms).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    } catch (_e) {
      return new Date(ms).toISOString().slice(11, 16);
    }
  }

  function formatTimeDivider(iso, nowMs) {
    var ms = parseMs(iso);
    if (isNaN(ms)) return String(iso || "");
    var ref = nowMs != null ? nowMs : Date.now();
    var d = new Date(ms);
    var today = new Date(ref);
    var yesterday = new Date(ref - 86400000);
    var clock = formatClock(ms);
    if (dayKey(ms) === dayKey(today.getTime())) return "Today " + clock;
    if (dayKey(ms) === dayKey(yesterday.getTime())) return "Yesterday " + clock;
    try {
      var opts = { month: "short", day: "numeric" };
      if (d.getFullYear() !== today.getFullYear()) opts.year = "numeric";
      return d.toLocaleDateString(undefined, opts) + ", " + clock;
    } catch (_e) {
      return d.toISOString().slice(0, 10) + " " + clock;
    }
  }

  function formatListTime(iso, nowMs) {
    var ms = parseMs(iso);
    if (isNaN(ms)) return "";
    var ref = nowMs != null ? nowMs : Date.now();
    var diffSec = (ref - ms) / 1000;
    if (diffSec < 60 && diffSec >= 0) return "now";
    if (dayKey(ms) === dayKey(ref)) return formatClock(ms);
    if (dayKey(ms) === dayKey(ref - 86400000)) return "Yesterday";
    try {
      return new Date(ms).toLocaleDateString(undefined, { month: "short", day: "numeric" });
    } catch (_e) {
      return new Date(ms).toISOString().slice(5, 10);
    }
  }

  function formatFullTime(iso) {
    var ms = parseMs(iso);
    if (isNaN(ms)) return String(iso || "");
    try { return new Date(ms).toLocaleString(); } catch (_e) { return String(iso); }
  }

  function snippetText(text, limit) {
    var lim = limit || 140;
    var clean = String(text == null ? "" : text).replace(/\s+/g, " ").trim();
    if (!clean) return "";
    return clean.length <= lim ? clean : clean.slice(0, lim - 1).trimEnd() + "…";
  }

  function isLongText(body) {
    var s = String(body == null ? "" : body);
    if (s.length > COLLAPSE_CHARS) return true;
    var lines = s.split(/\r?\n/);
    return lines.length > COLLAPSE_LINES;
  }

  function splitCsv(str) {
    if (!str) return [];
    return String(str).split(",").map(function (s) { return s.trim(); }).filter(Boolean);
  }

  function dedupeMessages(list) {
    var byId = {};
    var out = [];
    (list || []).forEach(function (m) {
      if (!m || m.id == null) return;
      if (!byId[m.id]) {
        byId[m.id] = true;
        out.push(m);
      }
    });
    out.sort(function (a, b) { return Number(a.id) - Number(b.id); });
    return out;
  }

  /**
   * Build chronological iMessage flow (oldest on top, newest at bottom) with:
   * - a centered time line on a new day or after hours of silence
   * - consecutive messages from the same sender in one run, until such a line
   * - small quotes when answering an older message (not the immediately preceding one)
   */
  function groupMessages(messages, opts) {
    opts = opts || {};
    var handles = opts.handles || {};
    var owner = opts.owner || "";
    var nowMs = opts.nowMs != null ? opts.nowMs : Date.now();
    var ordered = dedupeMessages(messages);
    var byId = {};
    ordered.forEach(function (m) { byId[m.id] = m; });

    var timeline = [];
    var currentGroup = null;
    var prevMsg = null;
    var prevMs = NaN;

    ordered.forEach(function (m) {
      var ms = parseMs(m.created);
      var needTimeSep = !prevMsg ||
        (dayKey(ms) && dayKey(prevMs) && dayKey(ms) !== dayKey(prevMs)) ||
        (!isNaN(ms) && !isNaN(prevMs) && (ms - prevMs) >= TIME_SEP_GAP_MS);

      if (needTimeSep) {
        timeline.push({ kind: "time", iso: m.created, label: formatTimeDivider(m.created, nowMs) });
        currentGroup = null;
      }

      var sender = canonicalHandle(m.author, handles);
      var key = sender.toLowerCase();
      var isMe = isOwnerAuthor(m.author, owner, handles);
      var colorSlot = isMe ? "me" : botColorSlot(m.author, handles);
      if (!currentGroup || currentGroup.key !== key) {
        currentGroup = {
          kind: "group",
          sender: sender,
          key: key,
          isMe: isMe,
          colorSlot: colorSlot,
          initials: botInitials(m.author, handles),
          items: [],
        };
        timeline.push(currentGroup);
      }

      var quote = null;
      if (m.parent != null && (!prevMsg || Number(prevMsg.id) !== Number(m.parent))) {
        var ref = byId[m.parent] || null;
        var qAuthorRaw = m.parent_author || (ref ? ref.author : "");
        var qAuthor = qAuthorRaw ? canonicalHandle(qAuthorRaw, handles) : "Earlier message";
        var qPreview = m.parent_preview || (ref ? snippetText(ref.body, 140) : "");
        var qIsMe = qAuthorRaw ? isOwnerAuthor(qAuthorRaw, owner, handles) : false;
        quote = {
          id: m.parent,
          author: qAuthor,
          preview: qPreview || ("Message #" + m.parent),
          colorSlot: qIsMe ? "me" : (qAuthorRaw ? botColorSlot(qAuthorRaw, handles) : 0),
        };
      }

      currentGroup.items.push({
        msg: m,
        pos: "single",
        quote: quote,
        collapsible: isLongText(m.body),
        timeShort: formatClock(ms),
        timeFull: formatFullTime(m.created),
      });

      prevMsg = m;
      prevMs = ms;
    });

    // Assign single / first / middle / last positions within each run
    timeline.forEach(function (entry) {
      if (entry.kind !== "group") return;
      var n = entry.items.length;
      for (var i = 0; i < n; i++) {
        entry.items[i].pos = n === 1 ? "single" : (i === 0 ? "first" : (i === n - 1 ? "last" : "middle"));
      }
    });

    return timeline;
  }

  function colorClass(slot) {
    return slot === "me" ? "bt-c-me" : ("bt-c-" + slot);
  }

  function renderAvatarCluster(participants, owner, handles) {
    var names = participants.filter(function (p) { return !isOwnerAuthor(p, owner, handles); });
    if (!names.length) names = participants.slice();
    if (!names.length) names = ["?"];
    var shown = names.slice(0, 3);
    var cls = "bt-cluster bt-cluster-" + shown.length;
    var h = '<span class="' + cls + '" aria-hidden="true">';
    shown.forEach(function (name) {
      var slot = isOwnerAuthor(name, owner, handles) ? "me" : botColorSlot(name, handles);
      h += avatarHtml(colorClass(slot), name, handles);
    });
    h += "</span>";
    return h;
  }

  // Where a long post is cut: under the last whole line that fits.
  function cutAtLine(body) {
    var top = body.getBoundingClientRect().top - body.scrollTop, range = document.createRange(), cut = 0;
    range.selectNodeContents(body);
    Array.prototype.forEach.call(range.getClientRects(), function (r) {
      if (r.height < 60 && r.bottom - top <= COLLAPSE_PX) cut = Math.max(cut, r.bottom - top + 3);
    });
    return Math.ceil(cut) || COLLAPSE_PX;
  }

  function renderBubbleBody(body, renderMarkdown) {
    if (typeof renderMarkdown === "function") return renderMarkdown(body);
    return '<pre class="plain">' + esc(body) + "</pre>";
  }

  // Who picked a message up, as small photos, and who it was sent to that hasn't. Nothing without a record.
  function readMarksHtml(msg, opts, tabStop) {
    var seen = msg.read_by || [], waiting = msg.unread || [];
    if (!seen.length && !waiting.length) return "";
    var handles = opts.handles || {}, owner = opts.owner || "";
    var mid = String(msg.id);
    var open = Boolean(opts.openReads && opts.openReads[mid]);
    function name(who) { return isOwnerAuthor(who, owner, handles) ? "you" : canonicalHandle(who, handles); }
    function face(who) {
      var slot = isOwnerAuthor(who, owner, handles) ? "bt-c-me" : colorClass(botColorSlot(who, handles));
      return '<span class="bt-read-face" title="' + esc(name(who)) + '">' + avatarHtml(slot, who, handles, true) + "</span>";
    }
    var said = [];
    if (seen.length) said.push("Read by " + seen.map(name).join(", "));
    if (waiting.length) said.push("Not read yet: " + waiting.map(name).join(", "));
    var h = '<div class="bt-reads"><button type="button" class="bt-reads-btn" tabindex="' + (tabStop ? "0" : "-1") +
      '" data-bt-reads="' + esc(mid) + '" aria-expanded="' + (open ? "true" : "false") + '" aria-label="' + esc(said.join(". ")) + '">';
    if (seen.length) h += '<span class="bt-reads-faces">' + seen.map(face).join("") + "</span>";
    if (waiting.length) {
      h += '<span class="bt-reads-wait"><span>not read yet</span><span class="bt-reads-faces">' +
        waiting.map(face).join("") + "</span></span>";
    }
    h += "</button>";
    h += '<span class="bt-reads-names" aria-hidden="true"' + (open ? "" : " hidden") + ">" + esc(said.join(" · ")) + "</span></div>";
    return h;
  }

  function renderTimelineHtml(timeline, opts) {
    opts = opts || {};
    var expanded = opts.expanded || {};
    var openDetails = opts.openDetails || {};
    var renderMarkdown = opts.renderMarkdown || null;
    var idPrefix = opts.idPrefix || "bt-msg-";
    var newest = timeline.length ? timeline[timeline.length - 1] : null;

    var h = '<ol class="bt-messages" role="list">';
    timeline.forEach(function (entry) {
      if (entry.kind === "time") {
        h += '<li class="bt-time-sep" role="separator"><time datetime="' + esc(entry.iso) + '">' +
          esc(entry.label) + "</time></li>";
        return;
      }
      var gCls = "bt-group " + (entry.isMe ? "bt-me " : "bt-bot ") + colorClass(entry.colorSlot);
      h += '<li class="' + gCls + '" data-sender="' + esc(entry.key) + '" data-color="' + esc(entry.colorSlot) + '">';
      h += '<div class="bt-sender-row">';
      h += '<span class="bt-sender">' + esc(entry.sender) + (entry.isMe ? " (you)" : "") + "</span>";
      h += "</div>";
      h += '<ol class="bt-run" role="list">';
      entry.items.forEach(function (item, idx) {
        var m = item.msg;
        var mid = String(m.id);
        var isExpanded = Boolean(expanded[mid]);
        var collapsed = item.collapsible && !isExpanded;
        var isLast = idx === entry.items.length - 1;
        var bodyId = idPrefix + "body-" + mid;

        var under = readMarksHtml(m, opts, entry === newest && isLast);
        if (opts.delivery && Number(opts.delivery.message) === Number(m.id) && opts.delivery.bots) {
          var states = opts.delivery.bots.filter(function (b) { return (m.read_by || []).indexOf(b.bot) < 0; });
          if (states.length) {
            under += '<div class="bt-delivery" aria-label="Delivery status">' + states.map(function (b) {
              return '<span class="bt-delivery-item">@' + esc(b.handle || b.bot) + ": " + esc(b.label || b.state) + "</span>";
            }).join("") + "</div>";
          }
        }

        h += '<li class="bt-row bt-row-' + item.pos + (under ? " has-under" : "") + '" id="' + idPrefix + esc(mid) +
          '" data-msg-id="' + esc(mid) + '">';
        if (!entry.isMe) {
          h += '<div class="bt-av-slot" aria-hidden="true">';
          if (isLast) {
            h += avatarHtml(colorClass(entry.colorSlot), entry.sender, {});
          }
          h += "</div>";
        }
        // One Tab stop for the whole chat, its newest message; the arrow keys go on from there (messageKeys).
        h += '<div class="bt-bubble" tabindex="' + (entry === newest && isLast ? "0" : "-1") + '">';
        // Who wrote it and when, for screen readers, on every bubble. The time everyone else sees is .bt-when.
        h += '<span class="bt-sr">' + esc(entry.sender) + (entry.isMe ? " (you)" : "") +
          (item.timeFull ? ", " + esc(item.timeFull) : "") + ": </span>";

        if (item.quote) {
          h += '<div class="bt-quote ' + colorClass(item.quote.colorSlot) + '">';
          h += '<button type="button" class="bt-quote-btn" data-bt-jump="' + esc(item.quote.id) + '" aria-label="Replying to ' +
            esc(item.quote.author) + ": " + esc(item.quote.preview) + '">';
          h += '<span class="bt-quote-author">Replying to ' + esc(item.quote.author) + "</span>";
          h += '<span class="bt-quote-text">' + esc(item.quote.preview) + "</span>";
          h += "</button></div>";
        }

        h += '<div class="bt-body-wrap' + (collapsed ? " is-collapsed" : "") + '" data-bt-msg="' + esc(mid) + '"' +
          (item.collapsible ? ' data-bt-long="1"' : "") + ">";
        h += '<div class="bt-body" id="' + esc(bodyId) + '">' + renderBubbleBody(m.body, renderMarkdown) + "</div>";
        h += "</div>";
        h += '<button type="button" class="bt-expand" data-bt-expand="' + esc(mid) + '" aria-expanded="' +
          (isExpanded ? "true" : "false") + '" aria-controls="' + esc(bodyId) + '"' +
          (item.collapsible ? "" : " hidden") + ">" + (isExpanded ? "Show less" : "Show more") + "</button>";

        if (m.detail) {
          var detOpen = openDetails[mid] ? " open" : "";
          h += '<details class="bt-detail" data-bt-detail="' + esc(mid) + '"' + detOpen + ">" +
            "<summary>Attached detail</summary><pre>" + esc(m.detail) + "</pre></details>";
        }

        if (m.withdrawn && (m.original_body || m.original_detail)) {
          h += '<details class="bt-detail bt-original" data-bt-original="' + esc(mid) + '">' +
            "<summary>Show original</summary>";
          if (m.original_body) h += "<pre>" + esc(m.original_body) + "</pre>";
          if (m.original_detail) h += "<pre>" + esc(m.original_detail) + "</pre>";
          h += "</details>";
        }
        if (m.can_withdraw && opts.csrf) {
          h += '<button type="button" class="bt-withdraw" data-bt-withdraw="' + esc(mid) + '">Take back</button>';
        }

        h += messageNumberHtml(m.chat, mid, entry === newest && isLast);
        h += "</div>";
        h += '<time class="bt-when" aria-hidden="true" datetime="' + esc(m.created) + '" title="' +
          esc(item.timeFull) + " · #" + esc(mid) + '">' + esc(item.timeShort) + "</time>";
        h += under;
        h += "</li>";
      });
      h += "</ol>";
      h += "</li>";
    });
    h += "</ol>";
    return h;
  }

  // A message's number, at its top right: click copies the words a bot needs to find it.
  function messageNumberHtml(chat, id, tabStop) {
    return '<button type="button" class="bt-num" tabindex="' + (tabStop ? "0" : "-1") + '" data-bt-num="chat ' + esc(chat) +
      ", message #" + esc(id) + '" aria-label="Copy chat ' + esc(chat) + ", message " + esc(id) + '">#' + esc(id) + "</button>";
  }

  function chatNumberHtml(chat) {
    return '<span class="bt-chat-num">Chat ' + esc(chat.id) + "</span>";
  }

  // The owner's three-dots button for one chat (only when the page has the owner's CSRF token).
  function chatMenuButtonHtml(chat, view) {
    if (!view || !view.csrf) return "";
    return '<button type="button" class="bt-chat-more" data-bt-menu="' + esc(chat.id) + '" aria-haspopup="menu" aria-expanded="false"' +
      ' aria-label="Options for ' + esc(chat.title) + '" title="Archive or delete">&#8943;</button>';
  }

  function renderProjectListHtml(view, state) {
    var projects = (view && view.projects) || [];
    var allChats = (view && view.chats) || [];
    var handles = (view && view.handles) || {};
    var owner = (view && view.owner) || "";
    var activeChat = state.chatId || 0;
    var nowMs = state.nowMs != null ? state.nowMs : Date.now();
    var isArchive = state && state.mode === "archive";

    if (isArchive) {
      var archivedChats = allChats.filter(function (c) { return Boolean(c.archived); });
      archivedChats.sort(function (a, b) {
        var ta = String(a.archived || a.latest_at || "");
        var tb = String(b.archived || b.latest_at || "");
        return tb.localeCompare(ta);
      });
      if (!archivedChats.length) {
        return '<p class="bt-empty"><strong>No archived chats yet</strong>Finished chats will appear here grouped by project.</p>';
      }
      var byProj = {};
      var order = [];
      var projMap = {};
      projects.forEach(function (p) { projMap[p.id] = p; });
      archivedChats.forEach(function (c) {
        var pid = Number(c.project);
        if (!byProj[pid]) { byProj[pid] = []; order.push(pid); }
        byProj[pid].push(c);
      });
      var ah = "";
      order.forEach(function (pid) {
        var p = projMap[pid] || { id: pid, name: "Project #" + pid };
        var list = byProj[pid];
        ah += '<details class="bt-project" data-project="' + esc(p.id) + '" open>';
        ah += '<summary class="bt-project-sum">';
        ah += '<span class="bt-project-name" title="' + esc(p.name) + '">' + esc(p.name) + "</span>";
        if (p.thread) {
          ah += '<a class="bt-project-link" href="/board#post-' + esc(p.thread) + '" data-bt-board-link="1">#' + esc(p.thread) + "</a>";
        }
        ah += "</summary>";
        ah += '<ul class="bt-chat-list" role="list">';
        list.forEach(function (c) {
          var isSelected = Number(c.id) === Number(activeChat) && !state.search;
          var parts = splitCsv(c.participants).map(function (b) { return canonicalHandle(b, handles); });
          var when = (c.archived || c.latest_at) ? formatListTime(c.archived || c.latest_at, nowMs) : "";
          ah += '<li class="bt-chat-row">';
          ah += '<button type="button" class="bt-chat-item" data-chat="' + esc(c.id) + '" aria-current="' +
            (isSelected ? "true" : "false") + '">';
          ah += renderAvatarCluster(parts, owner, handles);
          ah += '<span class="bt-chat-body">';
          ah += '<span class="bt-chat-top"><span class="bt-chat-title">' + esc(c.title) + "</span>" + chatNumberHtml(c);
          if (when) ah += '<span class="bt-chat-time">' + esc(when) + "</span>";
          ah += "</span>";
          if (c.closing) ah += '<span class="bt-chat-preview bt-archive-closing">' + esc(c.closing) + "</span>";
          ah += '<span class="bt-chat-sub"><span class="bt-chat-count">' + esc(parts.join(", ")) + "</span></span>";
          ah += "</span>";
          ah += "</button>" + chatMenuButtonHtml(c, view) + "</li>";
        });
        ah += "</ul></details>";
      });
      return ah;
    }

    var openChats = allChats.filter(function (c) { return !c.archived; });
    if (!projects.length && !openChats.length) {
      return '<p class="bt-empty"><strong>No project chats yet</strong>Bot conversations will appear here grouped by project.</p>';
    }

    var h = "";
    projects.forEach(function (p) {
      var list = openChats.filter(function (c) { return Number(c.project) === Number(p.id); });
      if (!list.length && (p.finished || Number(p.id) <= 1)) return;
      var containsActive = list.some(function (c) { return Number(c.id) === Number(activeChat); });
      var isOpen = !p.finished || containsActive;
      h += '<details class="bt-project" data-project="' + esc(p.id) + '"' + (isOpen ? " open" : "") + ">";
      h += '<summary class="bt-project-sum">';
      h += '<span class="bt-project-name" title="' + esc(p.name) + '">' + esc(p.name) + "</span>";
      if (p.thread) {
        h += '<a class="bt-project-link" href="/board#post-' + esc(p.thread) + '" data-bt-board-link="1">#' + esc(p.thread) + "</a>";
      }
      h += "</summary>";
      if (!list.length) {
        h += '<p class="meta" style="padding:4px 10px;">No open chats.</p>';
      } else {
        h += '<ul class="bt-chat-list" role="list">';
        list.forEach(function (c) {
          var isSelected = Number(c.id) === Number(activeChat) && !state.search;
          var parts = splitCsv(c.participants).map(function (b) { return canonicalHandle(b, handles); });
          var preview = "";
          if (c.last_preview) {
            preview = (c.last_author ? canonicalHandle(c.last_author, handles) + ": " : "") + c.last_preview;
          } else {
            preview = parts.join(", ");
          }
          var when = c.latest_at ? formatListTime(c.latest_at, nowMs) : "";
          h += '<li class="bt-chat-row">';
          h += '<button type="button" class="bt-chat-item" data-chat="' + esc(c.id) + '" aria-current="' +
            (isSelected ? "true" : "false") + '">';
          h += renderAvatarCluster(parts, owner, handles);
          h += '<span class="bt-chat-body">';
          h += '<span class="bt-chat-top"><span class="bt-chat-title">' + esc(c.title) + "</span>" + chatNumberHtml(c);
          if (when) h += '<span class="bt-chat-time">' + esc(when) + "</span>";
          h += "</span>";
          h += '<span class="bt-chat-preview">' + esc(preview) + "</span>";
          h += '<span class="bt-chat-sub"><span class="bt-chat-count">' + esc(c.total || 0) +
            (Number(c.total) === 1 ? " msg" : " msgs") + "</span>";
          h += "</span>";
          h += "</span>";
          h += "</button>" + chatMenuButtonHtml(c, view) + "</li>";
        });
        h += "</ul>";
      }
      h += "</details>";
    });
    return h || '<p class="bt-empty"><strong>No open chats</strong>Finished chats are in Archive.</p>';
  }

  function renderChatHeaderHtml(chat, project, view) {
    var handles = (view && view.handles) || {};
    var owner = (view && view.owner) || "";
    var parts = splitCsv(chat.participants);
    var h = '<button type="button" class="bt-back-btn" data-bt-back="1" aria-label="Back to chat list">← Chats</button>';
    h += '<div class="bt-head-info">';
    h += '<div class="bt-head-title-row">';
    h += '<h2 class="bt-head-title">' + esc(chat.title) + "</h2>" + chatNumberHtml(chat);
    if (project) {
      h += '<span class="bt-head-proj">' + esc(project.name) +
        (project.thread ? ' <a href="/board#post-' + esc(project.thread) + '">Board #' + esc(project.thread) + "</a>" : "") +
        "</span>";
    }
    if (chat.origin_project_name) {
      h += '<span class="bt-head-proj">From ' + esc(chat.origin_project_name) + "</span>";
    }
    if (chat.archived) {
      h += '<span class="bt-archived-tag">Archived' + (chat.memory ? " · " + esc(chat.memory) : "") + "</span>";
    }
    h += "</div>";
    if (parts.length) {
      h += '<div class="bt-roster" aria-label="Participants">';
      parts.forEach(function (b) {
        var name = canonicalHandle(b, handles);
        var isMe = isOwnerAuthor(b, owner, handles);
        var slot = isMe ? "me" : botColorSlot(b, handles);
        h += '<span class="bt-chip ' + colorClass(slot) + '"><span class="bt-chip-dot" aria-hidden="true"></span>' +
          esc(name) + (isMe ? " (you)" : "") + "</span>";
      });
      h += "</div>";
    }
    h += "</div>";
    h += chatMenuButtonHtml(chat, view).replace('class="bt-chat-more"', 'class="bt-chat-more bt-head-more"');
    return h;
  }

  /**
   * The column beside a chat on a wide window: what the chat's header holds, with room for each bot.
   */
  function renderChatInfoHtml(chat, project, view) {
    var handles = (view && view.handles) || {};
    var owner = (view && view.owner) || "";
    var h = "<h2>About this chat</h2><dl>";
    if (project) {
      h += "<dt>Project</dt><dd>" + esc(project.name) + (project.finished ? ' <span class="bt-project-tag">Finished</span>' : "") + "</dd>";
      if (project.finished_by) {
        h += "<dt>Finished by</dt><dd>" + esc(canonicalHandle(project.finished_by, handles)) + "</dd>";
      }
      if (project.lead) h += "<dt>Lead</dt><dd>" + esc(canonicalHandle(project.lead, handles)) + "</dd>";
      if (project.thread) {
        h += '<dt>Board</dt><dd><a href="/board#post-' + esc(project.thread) + '">Thread #' + esc(project.thread) + "</a></dd>";
      }
    }
    h += "<dt>Messages</dt><dd>" + esc(chat.total || 0) + "</dd>";
    if (chat.latest_at) h += "<dt>Latest</dt><dd>" + esc(formatFullTime(chat.latest_at)) + "</dd>";
    if (chat.origin_project_name) h += "<dt>Original project</dt><dd>" + esc(chat.origin_project_name) + "</dd>";
    if (chat.closing) h += "<dt>Closing</dt><dd>" + esc(chat.closing) + "</dd>";
    if (chat.archived) h += "<dt>Archived</dt><dd>" + (chat.memory ? esc(chat.memory) : "Yes") + "</dd>";
    h += "</dl>";
    var parts = splitCsv(chat.participants);
    if (parts.length) {
      h += "<h3>In this chat</h3><ul>";
      parts.forEach(function (b) {
        var isMe = isOwnerAuthor(b, owner, handles);
        var cls = colorClass(isMe ? "me" : botColorSlot(b, handles));
        h += "<li>" + avatarHtml(cls, b, handles, true) + '<span class="bt-info-name ' +
          cls + '">' + esc(canonicalHandle(b, handles)) + (isMe ? " (you)" : "") + "</span></li>";
      });
      h += "</ul>";
    }
    return h;
  }

  function renderSearchHeaderHtml(query, count) {
    var h = '<button type="button" class="bt-back-btn" data-bt-back="1" aria-label="Back to chat list">← Chats</button>';
    h += '<div class="bt-head-info">';
    h += '<div class="bt-head-title-row">';
    h += '<h2 class="bt-head-title">Search: “' + esc(query) + '”</h2>';
    h += '<span class="bt-head-proj">' + esc(count) + (count === 1 ? " match" : " matches") + "</span>";
    h += "</div></div>";
    h += '<button type="button" class="secondary small" data-bt-clear-search="1">Clear</button>';
    return h;
  }

  function renderSearchResultsHtml(view, state, opts) {
    var messages = (view && view.messages) || [];
    var chatsById = {};
    var projectsById = {};
    ((view && view.projects) || []).forEach(function (p) { projectsById[p.id] = p; });
    ((view && view.chats) || []).forEach(function (c) { chatsById[c.id] = c; });
    var handles = (view && view.handles) || {};
    var owner = (view && view.owner) || "";

    if (!messages.length) {
      return '<div class="bt-empty"><strong>No matching messages</strong>Try another word in open or archived chats.</div>';
    }

    var h = '<ol class="bt-search-hits" role="list">';
    messages.forEach(function (m) {
      var chat = chatsById[m.chat];
      var proj = chat ? projectsById[chat.project] : null;
      var sender = canonicalHandle(m.author, handles);
      var isMe = isOwnerAuthor(m.author, owner, handles);
      var slot = isMe ? "me" : botColorSlot(m.author, handles);
      var mid = String(m.id);
      var collapsed = isLongText(m.body) && !state.expanded[mid];
      var isExpanded = Boolean(state.expanded[mid]);
      var bodyId = "bt-hit-body-" + mid;

      h += '<li class="bt-group ' + (isMe ? "bt-me " : "bt-bot ") + colorClass(slot) + '">';
      h += '<div class="bt-hit-meta">';
      if (proj) h += "<span>" + esc(proj.name) + "</span> · ";
      h += '<button type="button" class="bt-open-hit" data-chat="' + esc(m.chat) + '">Open ' +
        esc(chat ? chat.title : ("Chat #" + m.chat)) + "</button>";
      h += '<time datetime="' + esc(m.created) + '">' + esc(formatTimeDivider(m.created, state.nowMs)) + "</time>";
      h += "</div>";
      h += '<div class="bt-sender-row"><span class="bt-sender">' + esc(sender) + (isMe ? " (you)" : "") + "</span></div>";
      h += '<div class="bt-row bt-row-single">';
      if (!isMe) {
        h += '<div class="bt-av-slot" aria-hidden="true">' + avatarHtml(colorClass(slot), m.author, handles) + "</div>";
      }
      h += '<div class="bt-bubble">';
      h += '<span class="bt-sr">' + esc(sender) + ": </span>";
      h += '<div class="bt-body-wrap' + (collapsed ? " is-collapsed" : "") + '" data-bt-msg="' + esc(mid) + '"' +
        (isLongText(m.body) ? ' data-bt-long="1"' : "") + ">";
      h += '<div class="bt-body" id="' + esc(bodyId) + '">' + renderBubbleBody(m.body, opts.renderMarkdown) + "</div></div>";
      h += '<button type="button" class="bt-expand" data-bt-expand="' + esc(mid) + '" aria-expanded="' +
        (isExpanded ? "true" : "false") + '" aria-controls="' + esc(bodyId) + '"' +
        (isLongText(m.body) ? "" : " hidden") + ">" + (isExpanded ? "Show less" : "Show more") + "</button>";
      h += messageNumberHtml(m.chat, mid, true);
      h += "</div></div></li>";
    });
    h += "</ol>";
    return h;
  }

  /**
   * Render legacy audience="bots" board threads as flat iMessage-style group chats
   * (no Reddit thread headers, no nested reply rails) using the exact same bot color system.
   */
  function renderLegacyFeedHtml(threads, opts) {
    opts = opts || {};
    var owner = opts.owner || "";
    var handles = opts.handles || {};
    var expanded = opts.expanded || {};
    var renderMarkdown = opts.renderMarkdown || null;

    if (!threads || !threads.length) return "";
    var h = '<div class="bt-legacy-section">';
    h += '<h2 class="bt-legacy-heading">Earlier Bot talk</h2>';
    threads.forEach(function (t) {
      var msgs = [{
        id: t.id,
        chat: t.id,
        author: t.author,
        created: t.created_at,
        body: t.body,
        parent: null,
        detail: null,
      }];
      (t.replies || []).slice().sort(function (a, b) { return a.id - b.id; }).forEach(function (r) {
        msgs.push({
          id: r.id,
          chat: t.id,
          author: r.author,
          created: r.created_at,
          body: r.body,
          parent: r.parent_id && r.parent_id !== t.id ? r.parent_id : null,
          detail: null,
        });
      });

      var rosterSet = {};
      var roster = [];
      msgs.forEach(function (m) {
        var name = canonicalHandle(m.author, handles);
        var k = name.toLowerCase();
        if (!rosterSet[k]) {
          rosterSet[k] = true;
          roster.push(name);
        }
      });

      var timeline = groupMessages(msgs, { owner: owner, handles: handles });
      h += '<section class="bt-legacy-card" id="post-' + esc(t.id) + '" data-id="' + esc(t.id) + '">';
      h += '<div class="bt-head"><div class="bt-head-info">';
      h += '<div class="bt-head-title-row"><h3 class="bt-head-title">' + esc(t.title || ("Chat #" + t.id)) + "</h3>";
      if (t.channel) h += '<span class="bt-head-proj">#' + esc(t.channel) + "</span>";
      if (t.status === "done") h += '<span class="bt-archived-tag">Archived</span>';
      h += "</div>";
      h += '<div class="bt-roster" aria-label="Participants">';
      roster.forEach(function (name) {
        var isMe = isOwnerAuthor(name, owner, handles);
        var slot = isMe ? "me" : botColorSlot(name, handles);
        h += '<span class="bt-chip ' + colorClass(slot) + '"><span class="bt-chip-dot" aria-hidden="true"></span>' +
          esc(name) + "</span>";
      });
      h += "</div></div></div>";
      h += '<div class="bt-stream">' + renderTimelineHtml(timeline, {
        expanded: expanded,
        renderMarkdown: renderMarkdown,
        idPrefix: "bt-legacy-",
      }) + "</div>";
      h += "</section>";
    });
    h += "</div>";
    return h;
  }

  /**
   * Drag a chat to the left and every message slides over to show its time at the right edge; let go and it springs back.
   * touch-action on .bt-stream (bot_talk.css) shares the work: the browser scrolls up and down by itself and keeps a finger
   * that goes right for its own back swipe, so nothing here has to hold an event up. When it takes the finger, pointercancel comes.
   */
  function slideTimes(root) {
    var EDGE = 24, SLOP = 8;     // px at the window's sides that belong to the phone's own swipes; px before a drag has a direction
    var touch = null;            // the finger that is down: {id, x, y, stream}
    var slide = null;            // while the messages follow it: {from, width, x}

    function list() { return touch.stream.querySelector(".bt-messages"); }

    function scrollsSideways(el, stream) {
      for (; el && el !== stream; el = el.parentElement) {
        if (el.scrollWidth > el.clientWidth + 1 && /auto|scroll/.test(getComputedStyle(el).overflowX)) return true;
      }
      return false;
    }

    // Only messages in view get their time: a chat can't scroll during a drag, and laying out hundreds would stutter.
    function start(el) {
      var view = touch.stream.getBoundingClientRect(), top = Math.max(view.top, 0), bottom = Math.min(view.bottom, window.innerHeight);
      Array.prototype.filter.call(el.querySelectorAll(".bt-row"), function (row) {
        var box = row.getBoundingClientRect();
        return box.bottom > top && box.top < bottom;
      }).forEach(function (row) { row.classList.add("is-timed"); });
      el.classList.remove("is-back");
      el.classList.add("is-slid");
    }

    function stop(el) {
      el.classList.remove("is-slid", "is-back");
      el.querySelectorAll(".is-timed").forEach(function (row) { row.classList.remove("is-timed"); });
    }

    function draw() {
      var el = list();
      if (!el) return;
      if (!el.classList.contains("is-slid")) start(el);
      el.style.transform = "translateX(" + slide.x + "px)";
    }

    function end() {
      var el = slide && list();
      if (el) {
        el.classList.add("is-back");
        el.style.transform = "";
        el.settling = setTimeout(function () { stop(el); }, 320);
      }
      touch = slide = null;
    }

    root.addEventListener("pointerdown", function (ev) {
      if (ev.pointerType === "mouse") return;
      if (touch) { end(); return; }                 // a second finger: a pinch, not a drag
      var stream = ev.isPrimary && ev.target.closest(".bt-stream");
      if (!stream || ev.clientX < EDGE || ev.clientX > window.innerWidth - EDGE || scrollsSideways(ev.target, stream)) return;
      touch = { id: ev.pointerId, x: ev.clientX, y: ev.clientY, stream: stream };
    });
    root.addEventListener("pointermove", function (ev) {
      if (!touch || ev.pointerId !== touch.id) return;
      if (!slide) {
        var dx = ev.clientX - touch.x, dy = Math.abs(ev.clientY - touch.y);
        if (Math.abs(dx) < SLOP && dy < SLOP) return;
        var el = list();
        if (dx > -SLOP || -dx <= dy || !el) { touch = null; return; }     // up, down or to the right: not ours
        clearTimeout(el.settling);
        var now = new DOMMatrix(getComputedStyle(el).transform).m41;      // a drag may catch it on its way back
        start(el);
        slide = { from: ev.clientX - now, width: el.querySelector(".is-timed .bt-when").offsetWidth, x: now };
        touch.stream.setPointerCapture(ev.pointerId);
      }
      slide.x = Math.max(-slide.width, Math.min(0, ev.clientX - slide.from));
      draw();
    });
    ["pointerup", "pointercancel"].forEach(function (kind) {
      root.addEventListener(kind, function (ev) { if (touch && ev.pointerId === touch.id) end(); });
    });

    return { redraw: function () { if (slide) draw(); } };   // after the messages were rendered again under the finger
  }

  /** From the chat, Up and Down go to the message at its edge, then from message to message, as do Home and End. */
  function messageKeys(root) {
    root.addEventListener("focusin", function (ev) {
      var bubble = ev.target.closest(".bt-messages .bt-bubble");
      if (!bubble) return;
      bubble.closest(".bt-messages").querySelectorAll('.bt-bubble[tabindex="0"]').forEach(function (b) { b.tabIndex = -1; });
      bubble.tabIndex = 0;
      bubble.closest(".bt-messages").querySelectorAll(".bt-num").forEach(function (b) { b.tabIndex = -1; });
      var number = bubble.querySelector(".bt-num");
      if (number) number.tabIndex = 0;
      bubble.closest(".bt-messages").querySelectorAll(".bt-reads-btn").forEach(function (b) { b.tabIndex = -1; });
      var marks = bubble.closest(".bt-row").querySelector(".bt-reads-btn");
      if (marks) marks.tabIndex = 0;
    });
    root.addEventListener("keydown", function (ev) {
      if (ev.ctrlKey || ev.altKey || ev.metaKey || ev.shiftKey || ["ArrowUp", "ArrowDown", "Home", "End"].indexOf(ev.key) < 0) return;
      var bubble = ev.target;
      if (!bubble.matches || !bubble.matches(".bt-stream, .bt-messages .bt-bubble")) return;
      var view = bubble.closest(".bt-stream").getBoundingClientRect(), box = bubble.getBoundingClientRect();
      if (bubble.matches(".bt-stream")) {
        if (ev.key === "Home" || ev.key === "End") return;
        var shown = Array.prototype.filter.call(bubble.querySelectorAll(".bt-messages .bt-bubble"), function (b) {
          var r = b.getBoundingClientRect();
          return r.bottom > view.top + 8 && r.top < view.bottom - 8;
        });
        if (!shown.length) return;
        ev.preventDefault();
        shown[ev.key === "ArrowUp" ? shown.length - 1 : 0].focus();
        return;
      }
      if (ev.key === "ArrowDown" ? box.bottom > view.bottom : ev.key === "ArrowUp" && box.top < view.top) return;  // scroll through a tall one first
      var all = Array.prototype.slice.call(bubble.closest(".bt-messages").querySelectorAll(".bt-bubble")), at = all.indexOf(bubble);
      var next = all[{ ArrowUp: at - 1, ArrowDown: at + 1, Home: 0, End: all.length - 1 }[ev.key]];
      ev.preventDefault();
      if (next) next.focus();
    });
  }

  /**
   * DOM controller wired into #projectTalk on /board.
   */
  function createController(opts) {
    var pane = opts.pane;
    var projectsEl = opts.projectsEl;
    var headerEl = opts.headerEl;
    var streamEl = opts.streamEl;
    var statusEl = opts.statusEl;
    var queryInput = opts.queryInput;
    var clearBtn = opts.clearBtn;
    var findForm = opts.findForm;
    var jumpNewBtn = opts.jumpNewBtn;
    var infoEl = opts.infoEl;
    var apiFetch = opts.api;
    var renderMarkdown = opts.renderMarkdown;
    var isVisible = opts.isVisible;
    var onOwnerKnown = opts.onOwnerKnown;
    var onReopen = opts.onReopen;
    var composerForm = opts.composerForm || null;
    var composerInput = opts.composerInput || null;
    var sendBtn = opts.sendBtn || null;
    var addNoticeEl = opts.addNoticeEl || null;
    var sendErrorEl = opts.sendErrorEl || null;
    var sendErrorTextEl = opts.sendErrorTextEl || null;
    var retryBtn = opts.retryBtn || null;
    var footEl = composerForm ? composerForm.closest(".bt-foot") : null;

    var linked = Number(new URLSearchParams(typeof location === "undefined" ? "" : location.search).get("chat")) || null;  // /board?tab=bots&chat=N
    var state = {
      view: null,
      mode: "chats",
      chatId: linked || 0,
      search: "",
      messages: [],
      more: false,
      loadingOlder: false,
      mobileView: linked ? "chat" : "list",
      expanded: {},
      openDetails: {},
      openReads: {},
      reported: {},      // messages this page has already told the server the owner was shown
      drafts: {},
      failedReq: {},
      composerChatId: 0,
      sending: false,
      version: 0,
      lastKey: "",
      atEnd: false,      // the newest message is in view: it stays there when lines move (the font arrives, the window changes)
    };

    function autoGrow() {
      if (!composerInput) return;
      composerInput.style.height = "auto";
      var next = Math.min(composerInput.scrollHeight || 36, 190);   // 8 lines, as max-height in bot_talk.css
      composerInput.style.height = next + "px";
    }

    function syncSend() {
      if (sendBtn && composerInput) sendBtn.disabled = state.sending || !composerInput.value.trim();
    }

    function saveDraft() {
      if (!composerInput || !state.composerChatId) return;
      state.drafts[state.composerChatId] = {
        text: composerInput.value,
        start: composerInput.selectionStart,
        end: composerInput.selectionEnd,
      };
    }

    function setSendError(msg) {
      if (!sendErrorEl) return;
      if (!msg) {
        sendErrorEl.hidden = true;
        if (sendErrorTextEl) sendErrorTextEl.textContent = "";
      } else {
        if (sendErrorTextEl) sendErrorTextEl.textContent = msg;
        sendErrorEl.hidden = false;
      }
    }

    function updateAddNotice() {
      if (!addNoticeEl || !composerInput || !state.view) return;
      var active = state.chatId ? findChat(state.chatId) : null;
      if (!active) { addNoticeEl.hidden = true; return; }
      var known = state.view.known_bots || [];
      if (!known.length) { addNoticeEl.hidden = true; return; }
      var handles = state.view.handles || {};
      var inChat = {};
      splitCsv(active.participants).forEach(function (b) {
        inChat[b.toLowerCase()] = true;
        inChat[canonicalHandle(b, handles).toLowerCase()] = true;
      });
      var knownMap = {};
      known.forEach(function (k) {
        knownMap[String(k.profile || "").toLowerCase()] = k.handle || k.profile;
        knownMap[String(k.handle || "").toLowerCase()] = k.handle || k.profile;
      });
      var toAdd = [];
      var seen = {};
      var re = /(?:^|[^\w@])@([\w-]{1,40})/g;
      var m;
      while ((m = re.exec(composerInput.value)) !== null) {
        var tok = m[1].toLowerCase();
        if (tok === "everyone" || inChat[tok]) continue;
        if (knownMap[tok] && !seen[knownMap[tok]]) {
          seen[knownMap[tok]] = true;
          toAdd.push("@" + knownMap[tok]);
        }
      }
      if (toAdd.length) {
        addNoticeEl.textContent = "Sending will add " + toAdd.join(", ") + " to this chat.";
        addNoticeEl.hidden = false;
        return;
      }
      var owner = (state.view && state.view.owner) || "";
      var bots = splitCsv(active.participants).filter(function (b) { return !isOwnerAuthor(b, owner, handles); });
      var namesNobody = !/(?:^|[^\w@])@[\w-]{1,40}/.test(composerInput.value);
      var lead = active.lead || "";
      var leadHandle = canonicalHandle(lead, handles) || lead;
      var leadInfo = null;
      known.forEach(function (k) {
        if (String(k.profile || "").toLowerCase() === String(lead).toLowerCase() || String(k.handle || "").toLowerCase() === String(leadHandle).toLowerCase()) leadInfo = k;
      });
      var allow = (state.view.webhook_allow || []).map(function (a) { return String(a).toLowerCase(); });
      var leadRemote = !leadInfo || leadInfo.remote || String(lead).toLowerCase() === "claude-ai" || String(leadHandle).toLowerCase() === "claude-ai";
      var leadWoken = allow.indexOf(String(lead).toLowerCase()) >= 0 || allow.indexOf(String(leadHandle).toLowerCase()) >= 0;
      if (bots.length > 2 && namesNobody && lead && leadRemote && !leadWoken) {
        addNoticeEl.textContent = leadHandle + " sees this at its next check. Use @ to wake someone else.";
        addNoticeEl.hidden = false;
      } else {
        addNoticeEl.hidden = true;
      }
    }

    function syncComposer(active) {
      if (!composerInput || !footEl) return;
      if (!active || state.search) {
        footEl.hidden = true;
        return;
      }
      footEl.hidden = false;
      composerInput.placeholder = active.archived ? "Write here to reopen this chat" : "Message this chat…";
      var handles = (state.view && state.view.handles) || {};
      var owner = (state.view && state.view.owner) || "";
      var chatBots = splitCsv(active.participants)
        .filter(function (b) { return !isOwnerAuthor(b, owner, handles); })
        .map(function (b) { return canonicalHandle(b, handles); });
      composerInput.dataset.mentionPriority = chatBots.join(",");
      var extras = chatBots.slice();
      ((state.view && state.view.known_bots) || []).forEach(function (k) {
        var h = k.handle || k.profile;
        if (h && extras.indexOf(h) < 0) extras.push(h);
      });
      extras.push("everyone");
      composerInput.dataset.mentionExtra = extras.join(",");

      if (state.composerChatId !== Number(active.id)) {
        saveDraft();
        state.composerChatId = Number(active.id);
        var saved = state.drafts[state.composerChatId];
        composerInput.value = saved ? saved.text : "";
        autoGrow();
        if (saved && typeof saved.start === "number" && document.activeElement === composerInput) {
          composerInput.setSelectionRange(saved.start, saved.end);
        }
        var fail = state.failedReq[state.composerChatId];
        setSendError(fail ? fail.error : "");
      }
      syncSend();
      updateAddNotice();
    }

    function newRequestId() {
      if (typeof crypto !== "undefined" && crypto.randomUUID) return "own-" + crypto.randomUUID();
      return "own-" + Date.now() + "-" + Math.random().toString(36).slice(2, 10);
    }

    async function sendComposer(isRetry) {
      if (!composerInput || state.sending || !state.chatId) return;
      var active = findChat(state.chatId);
      if (!active) return;
      var text = composerInput.value;
      if (!text.trim()) return;
      var cid = Number(active.id);
      var prevFail = state.failedReq[cid];
      var reqId = (prevFail && prevFail.text === text) ? prevFail.requestId : newRequestId();
      var csrf = (state.view && state.view.csrf) || "";
      state.sending = true;
      syncSend();
      setSendError("");
      try {
        var resp = await fetch("/api/board/talk/messages", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", "X-Bot-CSRF": csrf },
          body: JSON.stringify({ chat: cid, text: text, request_id: reqId }),
        });
        var body = {};
        try { body = await resp.json(); } catch (_) {}
        if (!resp.ok) {
          throw new Error(body.error || ("Send failed (" + resp.status + ")"));
        }
        delete state.failedReq[cid];
        var savedDraft = state.drafts[cid];
        if (!savedDraft || savedDraft.text === text) delete state.drafts[cid];
        // Clear only when the same chat is still open and nothing new was typed while it sent.
        if (Number(state.chatId) === cid && Number(state.composerChatId) === cid && composerInput.value === text) {
          composerInput.value = "";
          autoGrow();
          updateAddNotice();
          setSendError("");
        } else if (Number(state.composerChatId) === cid) {
          saveDraft();
        }
        var wasArchived = Boolean(active.archived);
        if (wasArchived && state.mode === "archive") {
          state.mode = "chats";
          if (onReopen) onReopen();
        }
        state.lastKey = "";
        await load({ chat: cid, scrollMode: "bottom", force: true });
        announce("Message sent.");
      } catch (err) {
        state.failedReq[cid] = { requestId: reqId, text: text, error: err && err.message ? err.message : "Could not send message." };
        setSendError(state.failedReq[cid].error);
        announce("Message failed to send.");
      } finally {
        state.sending = false;
        syncSend();
      }
    }

    function isNarrow() {
      return typeof window !== "undefined" && window.matchMedia && window.matchMedia("(max-width: 760px)").matches;
    }

    function announce(msg) {
      if (statusEl) statusEl.textContent = msg || "";
    }

    function syncMobileAttr() {
      pane.setAttribute("data-mobile-view", state.mobileView);
    }

    function isNearBottom() {
      if (!streamEl) return true;
      return (streamEl.scrollHeight - streamEl.scrollTop - streamEl.clientHeight) < 72;
    }

    function scrollToBottom(instant) {
      if (!streamEl) return;
      state.atEnd = true;
      function pin() {
        var prev = streamEl.style.scrollBehavior;
        if (instant) streamEl.style.scrollBehavior = "auto";
        streamEl.scrollTop = streamEl.scrollHeight;
        if (instant) streamEl.style.scrollBehavior = prev;
      }
      pin();
      if (typeof requestAnimationFrame === "function") {
        requestAnimationFrame(pin);
      }
      if (jumpNewBtn) jumpNewBtn.hidden = true;
    }

    function measureBubbles(container, expandedMap) {
      var rootEl = container || streamEl;
      var exp = expandedMap || state.expanded;
      if (!rootEl) return;
      rootEl.querySelectorAll(".bt-body-wrap").forEach(function (wrap) {
        var mid = wrap.dataset.btMsg;
        var body = wrap.querySelector(".bt-body");
        var btn = wrap.nextElementSibling;
        if (!body || !btn || !btn.classList.contains("bt-expand")) return;
        // Once it can be measured, only its real height counts: a folded code block is short.
        var tall = body.scrollHeight ? body.scrollHeight > COLLAPSE_PX : wrap.dataset.btLong === "1";
        if (!tall) {
          wrap.classList.remove("is-collapsed");
          body.style.maxHeight = "";
          btn.hidden = true;
          btn.setAttribute("aria-expanded", "false");
          return;
        }
        btn.hidden = false;
        var openNow = Boolean(exp[mid]);
        wrap.classList.toggle("is-collapsed", !openNow);
        body.style.maxHeight = openNow ? "" : cutAtLine(body) + "px";
        btn.textContent = openNow ? "Show less" : "Show more";
        btn.setAttribute("aria-expanded", openNow ? "true" : "false");
      });
    }

    function findChat(id) {
      var list = (state.view && state.view.chats) || [];
      for (var i = 0; i < list.length; i++) if (Number(list[i].id) === Number(id)) return list[i];
      return null;
    }

    function findProject(id) {
      var list = (state.view && state.view.projects) || [];
      for (var i = 0; i < list.length; i++) if (Number(list[i].id) === Number(id)) return list[i];
      return null;
    }

    function reportShown() {
      if (!streamEl || !streamEl.getBoundingClientRect || state.search || !state.chatId || !state.view || !isVisible()) return;
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      var view = streamEl.getBoundingClientRect();
      if (!view.height) return;   // the list or another tab is showing
      var owner = state.view.owner;
      var byId = {};
      state.messages.forEach(function (m) { byId[m.id] = m; });
      var ids = [];
      Array.prototype.forEach.call(streamEl.querySelectorAll(".bt-messages .bt-row"), function (row) {
        var m = byId[row.dataset.msgId];
        if (!m || m.from_owner || state.reported[m.id] || (m.read_by || []).indexOf(owner) >= 0 || ids.length >= 200) return;
        var box = row.getBoundingClientRect();
        if (box.bottom > view.top && box.top < view.bottom) ids.push(Number(m.id));
      });
      if (!ids.length) return;
      ids.forEach(function (id) { state.reported[id] = true; });
      fetch("/api/board/talk/reads", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-Bot-CSRF": state.view.csrf || "" },
        body: JSON.stringify({ chat: state.chatId, messages: ids }),
      }).then(function (resp) {
        if (!resp.ok) throw new Error("not recorded");
      }).catch(function () {
        ids.forEach(function (id) { delete state.reported[id]; });   // try again at the next look
      });
    }

    var reportTimer = null;
    function scheduleReport() {
      clearTimeout(reportTimer);
      reportTimer = setTimeout(reportShown, 200);   // once scrolling and new lines have settled
    }

    var slide = slideTimes(pane);
    messageKeys(pane);

    // The message in focus is found again after the chat is rendered anew.
    function focusedMessage() {
      var at = typeof document !== "undefined" && document.activeElement;
      var row = at && at.closest(".bt-messages .bt-row");
      if (!row || !streamEl.contains(row)) return null;
      return '[data-msg-id="' + row.dataset.msgId + '"] ' + (at.closest(".bt-reads-btn") ? ".bt-reads-btn" : at.closest(".bt-num") ? ".bt-num" : ".bt-bubble");
    }

    function renderAll(scrollMode) {
      if (!state.view) return;
      var reopenMenu = menuFor && { chat: menuFor.chat, header: menuFor.button.classList.contains("bt-head-more"),
        focused: menuEl && document.activeElement ? document.activeElement.dataset.btMenuAction : null };
      closeMenu(false);   // the buttons it hangs from are rendered again below
      function restoreMenu() {
        if (reopenMenu) {
                var againBtn = pane.querySelector((reopenMenu.header ? "#talkHeader" : "#talkProjects") +
                  ' .bt-chat-more[data-bt-menu="' + reopenMenu.chat + '"]');
                if (againBtn && againBtn.offsetParent !== null) {
                  openMenu(againBtn);
                  var keep = reopenMenu.focused && menuEl && menuEl.querySelector('[data-bt-menu-action="' + reopenMenu.focused + '"]');
                  if (keep) keep.focus();
                }
        }
      }
      var focused = focusedMessage();
      syncMobileAttr();
      if (clearBtn) clearBtn.hidden = !(queryInput && queryInput.value.trim());

      projectsEl.innerHTML = renderProjectListHtml(state.view, state);
      if (infoEl) infoEl.innerHTML = "";

      if (state.search) {
        syncComposer(null);
        var filteredMsgs = state.messages;
        if (state.mode === "archive") {
          var archSet = {};
          ((state.view && state.view.chats) || []).forEach(function (c) { if (c.archived) archSet[c.id] = true; });
          filteredMsgs = state.messages.filter(function (m) { return Boolean(archSet[m.chat]); });
        }
        headerEl.innerHTML = renderSearchHeaderHtml(state.search, filteredMsgs.length);
        streamEl.innerHTML = renderSearchResultsHtml(
          Object.assign({}, state.view, { messages: filteredMsgs }),
          state,
          { renderMarkdown: renderMarkdown }
        );
        measureBubbles(streamEl);
        streamEl.scrollTop = 0;
        if (jumpNewBtn) jumpNewBtn.hidden = true;
        restoreMenu();
        return;
      }

      var active = state.chatId ? findChat(state.chatId) : null;
      syncComposer(active);
      if (!active) {
        headerEl.innerHTML = '<button type="button" class="bt-back-btn" data-bt-back="1" aria-label="Back to chat list">← Chats</button>' +
          '<div class="bt-head-info"><h2 class="bt-head-title">Select a chat</h2></div>';
        streamEl.innerHTML = '<div class="bt-empty"><strong>Pick a conversation</strong>Choose a project chat from the list to follow along.</div>';
        if (jumpNewBtn) jumpNewBtn.hidden = true;
        restoreMenu();
        return;
      }

      var proj = findProject(active.project);
      headerEl.innerHTML = renderChatHeaderHtml(active, proj, state.view);
      if (infoEl) infoEl.innerHTML = renderChatInfoHtml(active, proj, state.view);

      var prevHeight = streamEl.scrollHeight;
      var prevTop = streamEl.scrollTop;
      var wasBottom = isNearBottom();

      var h = "";
      if (state.more && state.messages.length) {
        var oldest = state.messages[0].id;
        h += '<div class="bt-load-bar"><button type="button" class="bt-load-older" data-before="' +
          esc(oldest) + '">Load older messages</button></div>';
      }
      if (!state.messages.length) {
        h += '<div class="bt-empty"><strong>No messages yet</strong>Messages in this chat will show up here as bubbles.</div>';
      } else {
        var timeline = groupMessages(state.messages, {
          owner: state.view.owner,
          handles: state.view.handles,
        });
        h += renderTimelineHtml(timeline, {
          expanded: state.expanded,
          openDetails: state.openDetails,
          renderMarkdown: renderMarkdown,
          delivery: state.view && state.view.delivery,
          owner: state.view.owner,
          handles: state.view.handles,
          openReads: state.openReads,
          csrf: state.view && state.view.csrf,
        });
      }
      streamEl.innerHTML = h;
      measureBubbles(streamEl);
      slide.redraw();
      var again = focused && streamEl.querySelector(focused);
      if (again) again.focus({ preventScroll: true });

      if (scrollMode === "bottom") {
        scrollToBottom(true);
      } else if (scrollMode === "preserve-prepend") {
        var delta = streamEl.scrollHeight - prevHeight;
        streamEl.scrollTop = prevTop + Math.max(0, delta);
      } else if (scrollMode === "refresh") {
        if (wasBottom) {
          scrollToBottom(false);
        } else if (jumpNewBtn) {
          jumpNewBtn.hidden = false;
        }
      } else if (scrollMode === "stay" && wasBottom) {
        scrollToBottom(true);
      }
      scheduleReport();
      restoreMenu();
    }

    async function load(optsLoad) {
      optsLoad = optsLoad || {};
      if (!isVisible()) return;
      var version = ++state.version;
      var params = new URLSearchParams();
      var reqChat = optsLoad.chat != null ? optsLoad.chat : state.chatId;
      var reqBefore = optsLoad.before || 0;
      var reqSearch = optsLoad.search != null ? optsLoad.search : state.search;
      if (reqChat && !reqSearch) params.set("chat", String(reqChat));
      if (reqBefore) params.set("before", String(reqBefore));
      if (reqSearch) {
        params.set("q", reqSearch);
        params.set("archived", state.mode === "archive" ? "1" : "0");
      }

      try {
        var view = await apiFetch("/api/board/talk?" + params.toString());
        if (version !== state.version || !isVisible()) return;
        if (onOwnerKnown && view && (view.owner || view.handles)) {
          onOwnerKnown(view.owner, view.handles);
        }

        if (reqChat && !(view.chats || []).some(function (c) { return Number(c.id) === Number(reqChat); })) {
          reqChat = state.chatId = 0;  // a link to a chat that is gone: start as usual
          state.mobileView = "list";
          syncMobileAttr();
        }
        // First load on desktop: automatically open the most recently active chat in the active view.
        if (!reqChat && !reqSearch && view.chats && view.chats.length && !isNarrow()) {
          var matching = view.chats.filter(function (c) { return state.mode === "archive" ? Boolean(c.archived) : !c.archived; });
          if (matching.length) {
            state.view = view;
            state.chatId = Number(matching[0].id);
            return load({ chat: state.chatId, scrollMode: "bottom", force: true });
          }
        }

        var key = params.toString() + "::" + JSON.stringify(view);
        if (!optsLoad.force && !reqBefore && state.lastKey === key) {
          scheduleReport();   // the chat may have come back on screen without changing
          return;
        }
        state.lastKey = key;
        state.view = view;

        if (reqSearch) {
          state.messages = (view.messages || []).slice();
          state.more = Boolean(view.more);
          renderAll("top");
          announce(state.messages.length + (state.messages.length === 1 ? " search result" : " search results"));
          return;
        }

        if (reqBefore) {
          var combined = dedupeMessages((view.messages || []).concat(state.messages));
          state.messages = combined;
          state.more = Boolean(view.more);
          renderAll("preserve-prepend");
          announce("Loaded older messages.");
          return;
        }

        var prevLatest = state.messages.length ? state.messages[state.messages.length - 1].id : 0;
        // Merge newest page with any older pages already loaded for the same chat.
        var fresh = dedupeMessages(view.messages || []);
        if (optsLoad.keepLoaded && state.messages.length && fresh.length) {
          var earliestFresh = fresh[0].id;
          var keptOlder = state.messages.filter(function (m) { return Number(m.id) < Number(earliestFresh); });
          state.messages = dedupeMessages(keptOlder.concat(fresh));
        } else {
          state.messages = fresh;
          state.more = Boolean(view.more);
        }
        var nextLatest = state.messages.length ? state.messages[state.messages.length - 1].id : 0;
        var mode = optsLoad.scrollMode || (nextLatest === prevLatest ? "stay" : prevLatest ? "refresh" : "bottom");
        renderAll(mode);
      } catch (err) {
        state.lastKey = "";
        streamEl.innerHTML = '<div class="bt-empty"><strong>Could not load Bot talk</strong>' + esc(err.message) + "</div>";
      }
    }

    function openChat(chatId) {
      state.chatId = Number(chatId);
      state.search = "";
      if (queryInput) queryInput.value = "";
      state.messages = [];
      state.more = false;
      state.lastKey = "";
      state.mobileView = "chat";
      syncMobileAttr();
      load({ chat: state.chatId, scrollMode: "bottom", force: true }).then(function () {
        var chat = findChat(state.chatId);
        if (chat) announce("Opened chat " + chat.title);
      });
    }

    function clearSearch() {
      state.search = "";
      if (queryInput) queryInput.value = "";
      state.lastKey = "";
      if (state.chatId) {
        load({ chat: state.chatId, scrollMode: "bottom", force: true });
      } else {
        state.mobileView = "list";
        load({ force: true });
      }
    }

    // The owner's three-dots menu: Archive (open chats) and Delete (any chat).
    var menuEl = null;
    var menuFor = null;   // {chat, button}

    function closeMenu(refocus) {
      if (!menuEl) return;
      var btn = menuFor && menuFor.button;
      menuEl.remove();
      menuEl = null;
      menuFor = null;
      if (btn && btn.isConnected) {
        btn.setAttribute("aria-expanded", "false");
        if (refocus) btn.focus();
      }
    }

    function openMenu(btn) {
      var chatId = Number(btn.dataset.btMenu);
      var chat = findChat(chatId);
      if (!chat) return;
      var again = menuFor && menuFor.button === btn;
      closeMenu(false);
      if (again) return;
      menuEl = document.createElement("div");
      menuEl.className = "bt-chat-menu";
      menuEl.setAttribute("role", "menu");
      menuEl.setAttribute("aria-label", "Options for " + chat.title);
      var html = "";
      if (!chat.archived) {
        html += '<button type="button" role="menuitem" data-bt-menu-action="archive">Archive</button>';
      }
      html += '<button type="button" role="menuitem" class="danger" data-bt-menu-action="delete">Delete…</button>';
      menuEl.innerHTML = html;
      (pane.closest(".bt-shell") || document.body).appendChild(menuEl);
      var r = btn.getBoundingClientRect();
      var w = menuEl.offsetWidth;
      var hgt = menuEl.offsetHeight;
      var left = Math.max(8, Math.min(r.right - w, window.innerWidth - w - 8));
      var top = r.bottom + 4;
      if (top + hgt > window.innerHeight - 8) top = Math.max(8, r.top - hgt - 4);
      menuEl.style.left = left + "px";
      menuEl.style.top = top + "px";
      btn.setAttribute("aria-expanded", "true");
      menuFor = { chat: chatId, button: btn };
      var first = menuEl.querySelector("button");
      if (first) first.focus();
    }

    function afterChatGone(chatId, message) {
      closeMenu(false);
      delete state.drafts[chatId];
      if (Number(state.chatId) === Number(chatId)) {
        state.chatId = 0;
        state.messages = [];
        state.mobileView = "list";
        syncMobileAttr();
      }
      state.lastKey = "";
      announce(message);
      return load({ chat: state.chatId || undefined, force: true });
    }

    async function menuAction(action) {
      if (!menuFor) return;
      var chatId = menuFor.chat;
      var chat = findChat(chatId) || { id: chatId, title: "this chat" };
      var csrf = (state.view && state.view.csrf) || "";
      if (action === "delete" && !window.confirm('Delete "' + chat.title + '" and all its messages? This cannot be undone.')) {
        closeMenu(true);
        return;
      }
      closeMenu(false);
      var url = "/api/board/talk/chats/" + encodeURIComponent(chatId) + (action === "archive" ? "/archive" : "/delete");
      try {
        await apiFetch(url, {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Bot-CSRF": csrf },
          body: "{}",
        });
      } catch (err) {
        announce("Could not " + action + " chat " + chat.title + ": " + err.message);
        var status = pane.querySelector("#talkError");
        if (status) status.textContent = "Could not " + action + " this chat: " + err.message;
        state.lastKey = "";
        await load({ force: true });
        return;
      }
      await afterChatGone(chatId, (action === "archive" ? "Archived chat " : "Deleted chat ") + chat.title);
    }

    pane.addEventListener("click", function (ev) {
      var more = ev.target.closest && ev.target.closest("button[data-bt-menu]");
      if (more) {
        ev.preventDefault();
        ev.stopPropagation();
        openMenu(more);
        return;
      }
      if (menuEl && !menuEl.contains(ev.target)) closeMenu(false);

      var boardLink = ev.target.closest("a[data-bt-board-link]");
      if (boardLink) {
        ev.stopPropagation();
        return;
      }
      var back = ev.target.closest("[data-bt-back]");
      if (back) {
        state.mobileView = "list";
        syncMobileAttr();
        var activeBtn = projectsEl.querySelector('.bt-chat-item[aria-current="true"]') || projectsEl.querySelector(".bt-chat-item");
        if (activeBtn) activeBtn.focus();
        return;
      }
      var clr = ev.target.closest("[data-bt-clear-search]");
      if (clr) {
        clearSearch();
        if (queryInput) queryInput.focus();
        return;
      }
      var chatBtn = ev.target.closest("button[data-chat]");
      if (chatBtn) {
        openChat(chatBtn.dataset.chat);
        return;
      }
      var olderBtn = ev.target.closest("button[data-before]");
      if (olderBtn && !state.loadingOlder) {
        state.loadingOlder = true;
        olderBtn.disabled = true;
        load({ chat: state.chatId, before: Number(olderBtn.dataset.before), force: true })
          .finally(function () { state.loadingOlder = false; });
        return;
      }
      var readsBtn = ev.target.closest("button[data-bt-reads]");
      if (readsBtn) {
        var rid = readsBtn.dataset.btReads;
        var show = state.openReads[rid] = !state.openReads[rid];
        readsBtn.setAttribute("aria-expanded", show ? "true" : "false");
        if (readsBtn.nextElementSibling) readsBtn.nextElementSibling.hidden = !show;
        return;
      }
      var expBtn = ev.target.closest("button[data-bt-expand]");
      if (expBtn) {
        var mid = expBtn.dataset.btExpand;
        state.expanded[mid] = !state.expanded[mid];
        measureBubbles(expBtn.closest(".bt-bubble"));
        expBtn.focus();
        return;
      }
      var wdBtn = ev.target.closest("button[data-bt-withdraw]");
      if (wdBtn) {
        var wdId = wdBtn.dataset.btWithdraw;
        wdBtn.disabled = true;
        var wdCsrf = (state.view && state.view.csrf) || "";
        fetch("/api/board/talk/messages/" + encodeURIComponent(wdId) + "/withdraw", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", "X-Bot-CSRF": wdCsrf },
          body: "{}",
        }).then(function (resp) {
          return resp.json().catch(function () { return {}; }).then(function (body) {
            if (!resp.ok) throw new Error(body.error || ("Take back failed (" + resp.status + ")"));
            announce("Taken back.");
            return load();
          });
        }).catch(function (err) {
          wdBtn.disabled = false;
          announce(err.message || "Take back failed.");
        });
        return;
      }
      var numBtn = ev.target.closest("button[data-bt-num]");
      if (numBtn) {
        var words = numBtn.dataset.btNum, label = "#" + words.split("#")[1];
        var done = function (ok) {
          numBtn.textContent = ok ? "Copied" : "Copy failed";
          announce(ok ? "Copied " + words : "Could not copy " + words);
          setTimeout(function () { numBtn.textContent = label; }, 1400);
        };
        if (navigator.clipboard) navigator.clipboard.writeText(words).then(function () { done(true); }, function () { done(false); });
        else done(false);
        return;
      }
      var jumpBtn = ev.target.closest("button[data-bt-jump]");
      if (jumpBtn) {
        var targetId = jumpBtn.dataset.btJump;
        var row = streamEl.querySelector('[data-msg-id="' + targetId + '"] .bt-bubble');
        if (row) {
          row.scrollIntoView({ behavior: "smooth", block: "center" });
          row.focus();
          row.classList.add("bt-flash");
          setTimeout(function () { row.classList.remove("bt-flash"); }, 1400);
        } else {
          announce("Quoted message #" + targetId + " is earlier in this chat. Load older messages to view it.");
        }
        return;
      }
    });

    pane.addEventListener("toggle", function (ev) {
      var det = ev.target;
      if (det && det.matches && det.matches("details.bt-detail") && det.dataset.btDetail) {
        state.openDetails[det.dataset.btDetail] = Boolean(det.open);
      }
    }, true);

    // Keyboard navigation in chat list + Escape shortcuts
    projectsEl.addEventListener("keydown", function (ev) {
      var btn = ev.target.closest && ev.target.closest(".bt-chat-item");
      if (!btn) return;
      if (ev.key !== "ArrowDown" && ev.key !== "ArrowUp" && ev.key !== "Home" && ev.key !== "End") return;
      var items = Array.prototype.filter.call(projectsEl.querySelectorAll(".bt-chat-item"), function (el) {
        var det = el.closest("details.bt-project");
        return !det || det.open;
      });
      var idx = items.indexOf(btn);
      if (idx < 0) return;
      ev.preventDefault();
      var nextIdx = idx;
      if (ev.key === "ArrowDown") nextIdx = Math.min(items.length - 1, idx + 1);
      else if (ev.key === "ArrowUp") nextIdx = Math.max(0, idx - 1);
      else if (ev.key === "Home") nextIdx = 0;
      else if (ev.key === "End") nextIdx = items.length - 1;
      items[nextIdx].focus();
    });

    if (typeof document !== "undefined" && typeof document.addEventListener === "function") document.addEventListener("click", function (ev) {
      if (menuEl && !menuEl.contains(ev.target) && !(ev.target.closest && ev.target.closest("button[data-bt-menu]"))) {
        closeMenu(false);
      }
    });
    if (typeof document !== "undefined" && typeof document.addEventListener === "function") document.addEventListener("keydown", function (ev) {
      if (!menuEl) return;
      if (ev.key === "Escape") {
        ev.preventDefault();
        ev.stopPropagation();
        closeMenu(true);
        return;
      }
      if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        var items = Array.prototype.slice.call(menuEl.querySelectorAll("button"));
        var idx = items.indexOf(document.activeElement);
        ev.preventDefault();
        items[(idx + (ev.key === "ArrowDown" ? 1 : items.length - 1) + items.length) % items.length].focus();
      }
    }, true);
    pane.addEventListener("click", function (ev) {
      var item = ev.target.closest && ev.target.closest("button[data-bt-menu-action]");
      if (item) menuAction(item.dataset.btMenuAction);
    });
    if (projectsEl) projectsEl.addEventListener("scroll", function () { closeMenu(false); });

    pane.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") {
        if (menuEl) return;
        if (document.activeElement === queryInput && queryInput.value) {
          clearSearch();
          return;
        }
        if (isNarrow() && state.mobileView === "chat") {
          state.mobileView = "list";
          syncMobileAttr();
        }
      }
    });

    if (findForm) {
      findForm.addEventListener("submit", function (ev) {
        ev.preventDefault();
        var q = queryInput ? queryInput.value.trim() : "";
        state.search = q;
        state.lastKey = "";
        if (q) state.mobileView = "chat";
        load({ search: q, force: true });
      });
    }
    if (queryInput) {
      queryInput.addEventListener("input", function () {
        if (clearBtn) clearBtn.hidden = !queryInput.value.trim();
        if (!queryInput.value.trim() && state.search) clearSearch();
      });
    }
    if (clearBtn) {
      clearBtn.addEventListener("click", function () {
        clearSearch();
        if (queryInput) queryInput.focus();
      });
    }
    if (jumpNewBtn) {
      jumpNewBtn.addEventListener("click", function () {
        scrollToBottom(false);
      });
    }
    if (streamEl) {
      streamEl.addEventListener("scroll", function () {
        state.atEnd = isNearBottom();
        if (jumpNewBtn && state.atEnd) jumpNewBtn.hidden = true;
        scheduleReport();
      });
    }

    if (composerForm) {
      composerForm.addEventListener("submit", function (ev) {
        ev.preventDefault();
        sendComposer(false);
      });
    }
    if (composerInput) {
      composerInput.addEventListener("input", function () {
        autoGrow();
        syncSend();
        saveDraft();
        updateAddNotice();
      });
      composerInput.addEventListener("keyup", saveDraft);
      composerInput.addEventListener("click", saveDraft);
      composerInput.addEventListener("focus", function () {
        if (state.atEnd) setTimeout(function () { scrollToBottom(true); }, 60);
      });
      composerInput.addEventListener("keydown", function (ev) {
        if (ev.isComposing || ev.keyCode === 229) return;
        if (ev.key === "Enter" && !ev.shiftKey) {
          var isTouch = typeof window !== "undefined" && window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
          if (isTouch) return;
          ev.preventDefault();
          sendComposer(false);
        }
      });
    }
    if (retryBtn) {
      retryBtn.addEventListener("click", function () {
        sendComposer(true);
      });
    }
    if (typeof window !== "undefined" && window.visualViewport) {
      var syncViewport = function () {
        var vv = window.visualViewport;
        var kb = Math.max(0, Math.round(window.innerHeight - vv.height - vv.offsetTop));
        pane.style.setProperty("--bt-vv-bottom", kb + "px");
        if (kb > 0 && document.activeElement === composerInput) {
          scrollToBottom(true);
        }
      };
      window.visualViewport.addEventListener("resize", syncViewport);
      window.visualViewport.addEventListener("scroll", syncViewport);
    }

    function setMode(nextMode) {
      var m = nextMode === "archive" ? "archive" : "chats";
      if (state.mode === m) return;
      saveDraft();
      state.mode = m;
      state.lastKey = "";
      var active = state.chatId ? findChat(state.chatId) : null;
      var matches = active && (m === "archive" ? Boolean(active.archived) : !active.archived);
      if (!matches) {
        var pool = ((state.view && state.view.chats) || []).filter(function (c) {
          return m === "archive" ? Boolean(c.archived) : !c.archived;
        });
        if (!isNarrow() && pool.length) {
          openChat(pool[0].id);
          return;
        }
        state.chatId = 0;
        state.messages = [];
      }
      renderAll("bottom");
    }

    syncMobileAttr();

    return {
      load: function () { return load({ keepLoaded: true }); },
      refreshNow: function () { return load({ keepLoaded: true, force: true }); },
      openChat: openChat,
      setMode: setMode,
      scrollToBottom: scrollToBottom,
      measureBubbles: function (container, expandedMap) {
        measureBubbles(container, expandedMap);
        if (!container && state.atEnd) scrollToBottom(true);
      },
      state: state,
    };
  }

  var api = {
    PALETTE_SIZE: PALETTE_SIZE,
    TIME_SEP_GAP_MS: TIME_SEP_GAP_MS,
    COLLAPSE_PX: COLLAPSE_PX,
    COLLAPSE_CHARS: COLLAPSE_CHARS,
    esc: esc,
    canonicalHandle: canonicalHandle,
    botColorSlot: botColorSlot,
    botInitials: botInitials,
    avatarHtml: avatarHtml,
    cutAtLine: cutAtLine,
    isOwnerAuthor: isOwnerAuthor,
    formatTimeDivider: formatTimeDivider,
    formatListTime: formatListTime,
    formatFullTime: formatFullTime,
    snippetText: snippetText,
    isLongText: isLongText,
    dedupeMessages: dedupeMessages,
    groupMessages: groupMessages,
    renderTimelineHtml: renderTimelineHtml,
    chatMenuButtonHtml: chatMenuButtonHtml,
    renderProjectListHtml: renderProjectListHtml,
    renderChatHeaderHtml: renderChatHeaderHtml,
    renderChatInfoHtml: renderChatInfoHtml,
    renderSearchResultsHtml: renderSearchResultsHtml,
    renderLegacyFeedHtml: renderLegacyFeedHtml,
    createController: createController,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.HomebaseBotTalk = api;
  }
})(typeof window !== "undefined" ? window : globalThis);
