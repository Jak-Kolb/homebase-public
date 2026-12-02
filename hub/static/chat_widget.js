/* Reusable Ask panel. No inline handlers (CSP script-src 'self').
   Assistant answers are rendered with marked (GFM), with raw HTML escaped, plus LaTeX math
   (KaTeX), DOMPurify and highlight.js through chat_markdown.js when those are loaded. */
(function () {
  "use strict";

  var script = document.currentScript;
  if (!script) return;
  var toolId = script.getAttribute("data-tool-id") || "";
  var toolName = script.getAttribute("data-tool-name") || "Ask";
  if (!toolId) return;

  var OPEN_KEY = "sh-chat-open:" + toolId;
  var TUTOR_KEY = "sh-chat-tutor:" + toolId;
  var SUBJECT_KEY = "sh-chat-subject:" + toolId;
  var ASK_EMPTY = "Ask a question about this study tool. Your chat stays private to your account.";
  var TUTOR_EMPTY = "Tutor mode: say \u201cquiz me\u201d or name a topic, and you'll get one question at a time from your notes. Answer it and you'll be graded against the note.";

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (key) {
        if (key === "text") node.textContent = attrs[key];
        else node.setAttribute(key, attrs[key]);
      });
    }
    (children || []).forEach(function (child) {
      if (child) node.appendChild(child);
    });
    return node;
  }

  function escapeHtml(text) {
    return String(text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeUrl(raw) {
    var url = String(raw || "").replace(/&amp;/g, "&");
    if (/^https?:\/\//i.test(url)) return url;
    return "";
  }

  // The model's Markdown, without running anything it writes: raw HTML is
  // shown as text, images are dropped, and links must be http(s).
  var md = null;
  if (typeof marked !== "undefined" && marked.Marked) {
    md = new marked.Marked({ gfm: true });
    md.use({
      renderer: {
        html: function (token) {
          return escapeHtml(token && token.text ? token.text : "");
        },
        image: function (token) {
          return escapeHtml(token && token.text ? token.text : "");
        },
        link: function (token) {
          if (token && /^https?:\/\//i.test(token.href)) return false;
          return this.parser.parseInline(token && token.tokens ? token.tokens : []);
        },
      },
    });
  }

  function fallbackMarkdown(src) {
    var fences = [];
    var escaped = escapeHtml(src);
    var text = escaped.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, function (_, _lang, code) {
      fences.push("<pre><code>" + code + "</code></pre>");
      return "\0F" + (fences.length - 1) + "\0";
    });
    text = text.replace(/`([^`]+)`/g, "<code>$1</code>");
    text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    text = text.replace(/\*([^*]+)\*/g, "<em>$1</em>");
    text = text.replace(/^### (.+)$/gm, "<h3>$1</h3>");
    text = text.replace(/^## (.+)$/gm, "<h2>$1</h2>");
    text = text.replace(/^# (.+)$/gm, "<h1>$1</h1>");
    text = text.replace(/\[([^\]]+)\]\(([^)]+)\)/g, function (_, label, url) {
      var href = safeUrl(url);
      if (!href) return label;
      return '<a href="' + escapeHtml(href) + '" rel="noopener noreferrer" target="_blank">' + label + "</a>";
    });
    text = text.replace(/^(?:[-*] .+(?:\n|$))+/gm, function (block) {
      var items = block
        .trim()
        .split(/\n/)
        .map(function (line) {
          return "<li>" + line.replace(/^[-*] /, "") + "</li>";
        })
        .join("");
      return "<ul>" + items + "</ul>";
    });
    text = text.replace(/^(?:\d+\. .+(?:\n|$))+/gm, function (block) {
      var items = block
        .trim()
        .split(/\n/)
        .map(function (line) {
          return "<li>" + line.replace(/^\d+\. /, "") + "</li>";
        })
        .join("");
      return "<ol>" + items + "</ol>";
    });
    text = text
      .split(/\n{2,}/)
      .map(function (block) {
        if (!block) return "";
        if (/^\s*</.test(block)) return block;
        return "<p>" + block.replace(/\n/g, "<br>") + "</p>";
      })
      .join("");
    return text.replace(/\0F(\d+)\0/g, function (_, i) {
      return fences[Number(i)];
    });
  }

  function sanitizeRendered(root) {
    Array.prototype.slice.call(root.querySelectorAll("script,iframe,object,embed,link,meta")).forEach(function (node) {
      node.remove();
    });
    Array.prototype.slice.call(root.querySelectorAll("a")).forEach(function (a) {
      var href = a.getAttribute("href") || "";
      if (!safeUrl(href)) {
        a.removeAttribute("href");
      } else {
        a.setAttribute("href", safeUrl(href));
        a.setAttribute("target", "_blank");
        a.setAttribute("rel", "noopener noreferrer");
      }
    });
    Array.prototype.slice.call(root.querySelectorAll("*")).forEach(function (node) {
      Array.prototype.slice.call(node.attributes).forEach(function (attr) {
        var name = attr.name.toLowerCase();
        if (name.indexOf("on") === 0 || name === "srcdoc") {
          node.removeAttribute(attr.name);
        }
        if ((name === "href" || name === "src" || name === "xlink:href") && /^\s*javascript:/i.test(attr.value)) {
          node.removeAttribute(attr.name);
        }
      });
    });
  }

  // streaming: the answer is still arriving, so math that hasn't closed yet is held back.
  function renderMarkdown(src, streaming) {
    var html;
    if (md && window.ChatMarkdown) {
      html = window.ChatMarkdown.render(String(src || ""), {
        streaming: Boolean(streaming),
        parse: function (text) { return md.parse(text); },
      });
    } else {
      html = md ? md.parse(String(src || "")) : fallbackMarkdown(src || "");
    }
    var wrap = el("div", { class: "sh-chat-prose" });
    wrap.innerHTML = html;
    sanitizeRendered(wrap);
    if (window.ChatMarkdown) window.ChatMarkdown.highlight(wrap);
    return wrap;
  }

  var button = el("button", {
    type: "button",
    class: "sh-chat-btn",
    "aria-haspopup": "dialog",
    "aria-expanded": "false",
    "aria-controls": "sh-chat-panel",
  });
  button.textContent = "Ask";

  var title = el("strong");
  title.textContent = "Ask · " + toolName;

  // Tutor mode and the notes subject picker appear only when the server says notes are
  // available (the admin account with notes in the library).
  var tutorBtn = el("button", {
    type: "button",
    class: "sh-chat-tutor",
    "aria-pressed": "false",
    title: "Tutor mode: get quizzed on your notes",
    hidden: "hidden",
  });
  tutorBtn.textContent = "Tutor";
  var newBtn = el("button", { type: "button" });
  newBtn.textContent = "New";
  var closeBtn = el("button", { type: "button" });
  closeBtn.textContent = "Close";

  var header = el("div", { class: "sh-chat-header" }, [title, tutorBtn, newBtn, closeBtn]);
  var logEl = el("div", { class: "sh-chat-log", role: "log" });
  var empty = el("div", { class: "sh-chat-empty" });
  empty.textContent = ASK_EMPTY;
  logEl.appendChild(empty);

  var notice = el("div", {
    class: "sh-chat-notice",
    hidden: "hidden",
    role: "status",
  });

  var input = el("textarea", {
    rows: "1",
    maxlength: "16000",
    placeholder: "Ask a question…",
  });
  var sendBtn = el("button", { type: "submit" });
  sendBtn.textContent = "Send";
  var box = el("div", { class: "sh-chat-box" }, [input, sendBtn]);
  var foot = el("div", { class: "sh-chat-foot" });
  var notesSel = el("select", {
    class: "sh-chat-subject",
    "aria-label": "Which notes to use",
    title: "Which notes answers and quizzes use",
    hidden: "hidden",
  });
  foot.appendChild(el("span", { text: "Shift+Enter for a new line" }));
  foot.appendChild(notesSel);
  var form = el("form", { class: "sh-chat-form" }, [box, foot]);

  var DEFAULT_WIDTH = 420;
  var MIN_WIDTH = 300;
  var WIDTH_KEY = "sh-chat-width";
  var NARROW = 720;

  var handle = el("div", {
    class: "sh-chat-resize",
    role: "separator",
    "aria-orientation": "vertical",
    "aria-label": "Resize chat panel",
    title: "Drag to resize",
  });
  var panel = el("div", {
    id: "sh-chat-panel",
    class: "sh-chat-panel",
    hidden: "hidden",
    role: "dialog",
    "aria-label": "Ask",
  }, [handle, header, logEl, notice, form]);
  var resizeMask = el("div", { class: "sh-chat-resize-mask" });

  function isNarrow() {
    return window.innerWidth <= NARROW;
  }

  function maxWidth() {
    return Math.min(900, Math.max(MIN_WIDTH, window.innerWidth - 320));
  }

  function clampWidth(px) {
    var n = Number(px);
    if (!isFinite(n)) n = DEFAULT_WIDTH;
    return Math.round(Math.min(maxWidth(), Math.max(MIN_WIDTH, n)));
  }

  function readSavedWidth() {
    try {
      var raw = localStorage.getItem(WIDTH_KEY);
      if (raw == null || raw === "") return DEFAULT_WIDTH;
      var n = parseInt(raw, 10);
      if (!isFinite(n)) return DEFAULT_WIDTH;
      return n;
    } catch (_) {
      return DEFAULT_WIDTH;
    }
  }

  function saveWidth(px) {
    try {
      localStorage.setItem(WIDTH_KEY, String(px));
    } catch (_) { /* not remembered */ }
  }

  function applyWidth(px, persist) {
    var w = clampWidth(px);
    document.documentElement.style.setProperty("--sh-chat-width", w + "px");
    if (persist) saveWidth(w);
    return w;
  }

  function currentPanelWidth() {
    var raw = getComputedStyle(document.documentElement).getPropertyValue("--sh-chat-width");
    var n = parseInt(raw, 10);
    if (isFinite(n)) return n;
    var w = panel.getBoundingClientRect().width;
    return w || clampWidth(readSavedWidth());
  }

  applyWidth(readSavedWidth(), false);

  var dragging = false;
  var startX = 0;
  var startW = 0;

  function onResizePointerDown(ev) {
    if (isNarrow()) return;
    if (ev.pointerType === "mouse" && ev.button !== 0) return;
    ev.preventDefault();
    ev.stopPropagation();
    dragging = true;
    startX = ev.clientX;
    startW = currentPanelWidth();
    document.documentElement.classList.add("sh-chat-resizing");
    if (!resizeMask.parentNode && document.body) document.body.appendChild(resizeMask);
    try {
      handle.setPointerCapture(ev.pointerId);
    } catch (_) { /* capture is best-effort */ }
  }

  function onResizePointerMove(ev) {
    if (!dragging) return;
    ev.preventDefault();
    applyWidth(startW + (startX - ev.clientX), false);
  }

  function onResizePointerUp(ev) {
    if (!dragging) return;
    dragging = false;
    document.documentElement.classList.remove("sh-chat-resizing");
    if (resizeMask.parentNode) resizeMask.parentNode.removeChild(resizeMask);
    if (ev && ev.pointerId != null) {
      try {
        handle.releasePointerCapture(ev.pointerId);
      } catch (_) { /* already released */ }
    }
    applyWidth(currentPanelWidth(), true);
  }

  var notesInfo = null;
  var tutorOn = false;

  function readPref(key) {
    try {
      return localStorage.getItem(key);
    } catch (_) {
      return null;
    }
  }

  function writePref(key, value) {
    try {
      if (value == null) localStorage.removeItem(key);
      else localStorage.setItem(key, value);
    } catch (_) { /* not remembered */ }
  }

  function notesReady() {
    return Boolean(notesInfo && notesInfo.available);
  }

  function updateMode() {
    var on = notesReady() && tutorOn;
    tutorBtn.setAttribute("aria-pressed", on ? "true" : "false");
    tutorBtn.classList.toggle("on", on);
    empty.textContent = on ? TUTOR_EMPTY : ASK_EMPTY;
    if (!chatOff) {
      input.placeholder = on ? "Say \u201cquiz me\u201d, a topic, or your answer\u2026" : "Ask a question\u2026";
    }
  }

  function setupNotes(info) {
    notesInfo = info && typeof info === "object" ? info : null;
    if (!notesReady()) {
      tutorBtn.hidden = true;
      notesSel.hidden = true;
      updateMode();
      return;
    }
    tutorOn = readPref(TUTOR_KEY) === "1";
    notesSel.replaceChildren(el("option", { value: "", text: "All notes" }));
    (notesInfo.subjects || []).forEach(function (name) {
      notesSel.appendChild(el("option", { value: name, text: name }));
    });
    var saved = readPref(SUBJECT_KEY);
    var pick = saved != null ? saved : notesInfo.default_subject || "";
    if ((notesInfo.subjects || []).indexOf(pick) === -1) pick = "";
    notesSel.value = pick;
    tutorBtn.hidden = false;
    notesSel.hidden = false;
    updateMode();
  }

  // Citations: no list under answers. Inline [n] markers become small links that open the
  // cited note; nothing is linked when the answer says the notes don't cover it.
  function addSources(bubble, info) {
    if (!info || typeof info !== "object" || !bubble.isConnected) return;
    bubble.__notes = info;
    linkCitations(bubble);
  }

  var NOT_COVERED = /^\s*(your )?notes don['\u2019]?t cover this/i;
  var CITE = /[\[\u3010](\d{1,2}(?:\s*,\s*\d{1,2})*)[\]\u3011]/g;  // [2] or 【2】

  function linkCitations(bubble) {
    var info = bubble.__notes;
    var byN = {};
    (Array.isArray(info && info.sources) ? info.sources : []).forEach(function (src) {
      var url = String(src.url || "");
      if (url.indexOf("/notes#view=") !== 0) return;  // only links into the Materials page
      byN[src.n] = src;
    });
    if (!Object.keys(byN).length || NOT_COVERED.test(bubble.textContent || "")) return;
    var walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT);
    var hits = [];
    for (var node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node.parentNode.closest("a, code, pre, .sh-chat-cite")) continue;
      CITE.lastIndex = 0;
      if (CITE.test(node.nodeValue)) hits.push(node);
    }
    hits.forEach(function (node) {
      var frag = document.createDocumentFragment();
      var text = node.nodeValue, last = 0;
      text.replace(CITE, function (whole, nums, at) {
        frag.appendChild(document.createTextNode(text.slice(last, at)));
        last = at + whole.length;
        var sup = el("sup", { class: "sh-chat-cite" });
        nums.split(",").forEach(function (raw, i) {
          var src = byN[Number(raw.trim())];
          if (i) sup.appendChild(document.createTextNode(","));
          if (!src) { sup.appendChild(document.createTextNode(raw.trim())); return; }
          var link = el("a", { href: String(src.url), target: "_blank", rel: "noopener" });
          link.textContent = String(src.n);
          link.title = [src.title || src.path, src.where].filter(Boolean).join(" \u00b7 ");
          sup.appendChild(link);
        });
        frag.appendChild(sup);
        return whole;
      });
      frag.appendChild(document.createTextNode(text.slice(last)));
      node.parentNode.replaceChild(frag, node);
    });
  }

  var abortCtl = null;
  var loaded = false;
  var painting = null;
  var chatOff = false;

  function setChatOff(message) {
    chatOff = true;
    notice.hidden = false;
    notice.textContent = message || "Chat is turned off right now while the owner uses the computer.";
    input.disabled = true;
    input.placeholder = "Chat is turned off right now.";
    sendBtn.disabled = true;
    sendBtn.classList.remove("stop");
    sendBtn.textContent = "Send";
    sendBtn.type = "submit";
    abortCtl = null;
  }

  function setEmptyVisible() {
    var has = logEl.querySelector(".sh-chat-msg");
    empty.hidden = Boolean(has);
    if (!has && empty.parentNode !== logEl) logEl.appendChild(empty);
  }

  function thinkingEl() {
    return el("div", { class: "sh-chat-thinking", text: "Thinking…" });
  }

  function addMessage(role, text, asMarkdown) {
    var msg = el("div", { class: "sh-chat-msg " + role });
    if (role === "assistant" && asMarkdown) {
      if (text) msg.appendChild(renderMarkdown(text));
      else msg.appendChild(thinkingEl());
    } else {
      msg.textContent = text;
    }
    logEl.appendChild(msg);
    setEmptyVisible();
    logEl.scrollTop = logEl.scrollHeight;
    return msg;
  }

  function paintAssistant(bubble, text) {
    if (painting) return;
    painting = requestAnimationFrame(function () {
      painting = null;
      if (!bubble.isConnected) return;
      var pinned = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 40;
      bubble.replaceChildren(renderMarkdown(text, true));
      if (pinned) logEl.scrollTop = logEl.scrollHeight;
    });
  }

  function flushAssistant(bubble, text) {
    if (painting) {
      cancelAnimationFrame(painting);
      painting = null;
    }
    if (!bubble.isConnected) return;
    bubble.replaceChildren(renderMarkdown(text));
    if (bubble.__notes) linkCitations(bubble);
    logEl.scrollTop = logEl.scrollHeight;
  }

  function setBusy(busy) {
    if (chatOff) {
      input.disabled = true;
      sendBtn.disabled = true;
      return;
    }
    input.disabled = busy;
    if (busy) {
      sendBtn.textContent = "Stop";
      sendBtn.classList.add("stop");
      sendBtn.type = "button";
    } else {
      sendBtn.textContent = "Send";
      sendBtn.classList.remove("stop");
      sendBtn.type = "submit";
      abortCtl = null;
    }
  }

  function autosize() {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
  }

  async function loadHistory() {
    var resp = await fetch("/api/chat/" + encodeURIComponent(toolId) + "/history", {
      credentials: "same-origin",
    });
    if (!resp.ok) return;
    var data = await resp.json();
    setupNotes(data.notes);
    (data.messages || []).forEach(function (item) {
      if (item.role === "user") addMessage("user", item.content, false);
      else if (item.role === "assistant") {
        var msg = addMessage("assistant", item.content, true);
        if (item.notes) addSources(msg, item.notes);
      }
    });
    setEmptyVisible();
    if (data.disabled) {
      setChatOff(data.disabled_message || data.error);
    }
  }

  function isSavedOpen() {
    try {
      return sessionStorage.getItem(OPEN_KEY) === "1";
    } catch (_) {
      return false;
    }
  }

  function rememberOpen(open) {
    try {
      if (open) sessionStorage.setItem(OPEN_KEY, "1");
      else sessionStorage.removeItem(OPEN_KEY);
    } catch (_) { /* not remembered */ }
  }

  function openPanel() {
    panel.hidden = false;
    button.hidden = true;
    document.documentElement.classList.add("sh-chat-docked");
    button.setAttribute("aria-expanded", "true");
    rememberOpen(true);
    if (!loaded) {
      loaded = true;
      loadHistory().catch(function () {
        addMessage("error", "Could not load earlier messages.", false);
      });
    }
    input.focus();
  }

  function closePanel() {
    panel.hidden = true;
    button.hidden = false;
    document.documentElement.classList.remove("sh-chat-docked");
    button.setAttribute("aria-expanded", "false");
    rememberOpen(false);
  }

  async function clearHistory() {
    var resp = await fetch("/api/chat/" + encodeURIComponent(toolId) + "/history", {
      method: "DELETE",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
    });
    if (!resp.ok) return;
    Array.prototype.slice.call(logEl.querySelectorAll(".sh-chat-msg, .sh-chat-sources")).forEach(function (node) {
      node.remove();
    });
    setEmptyVisible();
  }

  async function readError(resp) {
    var ctype = resp.headers.get("content-type") || "";
    if (ctype.indexOf("application/json") !== -1) {
      try {
        var data = await resp.json();
        if (data && data.disabled) {
          setChatOff(data.error || data.disabled_message);
        }
        return data.error || "Something went wrong.";
      } catch (_) {
        return "Something went wrong.";
      }
    }
    return "Something went wrong.";
  }

  function visiblePageText() {
    if (!document.body || !document.createTreeWalker) return "";
    var parts = [];
    var walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT, {
      acceptNode: function (node) {
        var parent = node.parentElement;
        if (!parent) return NodeFilter.FILTER_REJECT;
        if (parent.closest(".sh-chat-btn, .sh-chat-panel, script, style, noscript")) {
          return NodeFilter.FILTER_REJECT;
        }
        try {
          var style = window.getComputedStyle(parent);
          if (style && (style.display === "none" || style.visibility === "hidden")) {
            return NodeFilter.FILTER_REJECT;
          }
        } catch (_) { /* ignore */ }
        return NodeFilter.FILTER_ACCEPT;
      },
    });
    var node;
    while ((node = walker.nextNode())) {
      var piece = String(node.nodeValue || "").replace(/\s+/g, " ").trim();
      if (piece) parts.push(piece);
      if (parts.join(" ").length > 4000) break;
    }
    return parts.join(" ").replace(/\s+/g, " ").trim().slice(0, 3500);
  }

  async function sendMessage(text) {
    addMessage("user", text, false);
    var bubble = addMessage("assistant", "", true);
    var assembled = "";
    var notesMeta = null;
    abortCtl = new AbortController();
    setBusy(true);
    var payload = {
      message: text,
      page: {
        title: document.title || "",
        url: location.pathname + location.search,
        text: visiblePageText(),
      },
    };
    if (notesReady()) {
      payload.mode = tutorOn ? "tutor" : "ask";
      payload.notes_subject = notesSel.value || "";
      // On a material page (/notes#view=<path>) the tutor can read "this chapter" directly.
      var viewing = /^#view=(.+)$/.exec(location.hash || "");
      if (viewing && location.pathname === "/notes") {
        try { payload.notes_path = decodeURIComponent(viewing[1]); } catch (_) { /* bad hash */ }
      }
    }
    try {
      var resp = await fetch("/api/chat/" + encodeURIComponent(toolId), {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        signal: abortCtl.signal,
        body: JSON.stringify(payload),
      });
      var ctype = resp.headers.get("content-type") || "";
      if (!resp.ok && ctype.indexOf("application/json") !== -1) {
        bubble.className = "sh-chat-msg error";
        bubble.textContent = await readError(resp);
        return;
      }
      if (!resp.body) {
        bubble.className = "sh-chat-msg error";
        bubble.textContent = await readError(resp);
        return;
      }
      var reader = resp.body.getReader();
      var decoder = new TextDecoder();
      var buf = "";
      while (true) {
        var step = await reader.read();
        if (step.done) break;
        buf += decoder.decode(step.value, { stream: true });
        var lines = buf.split("\n");
        buf = lines.pop();
        lines.forEach(function (line) {
          if (!line.trim()) return;
          var ev;
          try {
            ev = JSON.parse(line);
          } catch (_) {
            return;
          }
          if (ev.t === "text" && typeof ev.d === "string") {
            assembled += ev.d;
            paintAssistant(bubble, assembled);
          } else if (ev.t === "notes" && ev.d && typeof ev.d === "object") {
            notesMeta = ev.d;
          } else if (ev.t === "error") {
            bubble.className = "sh-chat-msg error";
            bubble.textContent = ev.d || "The tutor ran into a problem.";
          }
        });
      }
      if (notesMeta && assembled && bubble.className.indexOf("error") === -1) {
        addSources(bubble, notesMeta);
      }
      if (!assembled && bubble.className.indexOf("error") === -1) {
        bubble.className = "sh-chat-msg error";
        bubble.textContent = "No reply came back. Please try again.";
      } else if (assembled && bubble.className.indexOf("error") === -1) {
        flushAssistant(bubble, assembled);
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        if (!assembled) {
          bubble.className = "sh-chat-msg error";
          bubble.textContent = "Stopped.";
        } else {
          flushAssistant(bubble, assembled);
        }
      } else {
        bubble.className = "sh-chat-msg error";
        bubble.textContent = "Could not reach the tutor.";
      }
    } finally {
      setBusy(false);
      input.focus();
    }
  }

  handle.addEventListener("pointerdown", onResizePointerDown);
  handle.addEventListener("pointermove", onResizePointerMove);
  handle.addEventListener("pointerup", onResizePointerUp);
  handle.addEventListener("pointercancel", onResizePointerUp);
  handle.addEventListener("dblclick", function (ev) {
    if (isNarrow()) return;
    ev.preventDefault();
    applyWidth(DEFAULT_WIDTH, true);
  });
  handle.addEventListener("dragstart", function (ev) { ev.preventDefault(); });
  window.addEventListener("pointermove", onResizePointerMove);
  window.addEventListener("pointerup", onResizePointerUp);
  window.addEventListener("pointercancel", onResizePointerUp);
  window.addEventListener("resize", function () {
    if (isNarrow()) return;
    applyWidth(readSavedWidth(), false);
  });

  tutorBtn.addEventListener("click", function () {
    tutorOn = !tutorOn;
    writePref(TUTOR_KEY, tutorOn ? "1" : null);
    updateMode();
    input.focus();
  });
  notesSel.addEventListener("change", function () {
    writePref(SUBJECT_KEY, notesSel.value);
  });
  button.addEventListener("click", openPanel);
  closeBtn.addEventListener("click", closePanel);
  newBtn.addEventListener("click", function () {
    clearHistory().catch(function () {
      addMessage("error", "Could not start a new conversation.", false);
    });
  });
  sendBtn.addEventListener("click", function (ev) {
    if (sendBtn.classList.contains("stop")) {
      ev.preventDefault();
      if (abortCtl) abortCtl.abort();
    }
  });
  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    if (sendBtn.classList.contains("stop")) return;
    var text = input.value.trim();
    if (!text) return;
    input.value = "";
    autosize();
    sendMessage(text);
  });
  input.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter" && !ev.shiftKey) {
      ev.preventDefault();
      form.requestSubmit();
    }
  });
  input.addEventListener("input", autosize);

  function attach() {
    document.body.appendChild(button);
    document.body.appendChild(panel);
    if (isSavedOpen()) openPanel();
  }
  if (document.body) attach();
  else document.addEventListener("DOMContentLoaded", attach);
})();
