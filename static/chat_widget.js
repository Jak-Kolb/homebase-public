/* Reusable Ask panel. No inline handlers (CSP script-src 'self'). */
(function () {
  "use strict";

  var script = document.currentScript;
  if (!script) return;
  var toolId = script.getAttribute("data-tool-id") || "";
  var toolName = script.getAttribute("data-tool-name") || "Ask";
  if (!toolId) return;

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

  function renderMarkdown(src) {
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

  var button = el("button", {
    type: "button",
    class: "sh-chat-btn",
    "aria-haspopup": "dialog",
    text: "Ask",
  });
  button.textContent = "Ask";

  var title = el("strong");
  title.textContent = "Ask · " + toolName;

  var newBtn = el("button", { type: "button" });
  newBtn.textContent = "New";
  var closeBtn = el("button", { type: "button" });
  closeBtn.textContent = "Close";

  var header = el("div", { class: "sh-chat-header" }, [title, newBtn, closeBtn]);
  var logEl = el("div", { class: "sh-chat-log", role: "log" });
  var empty = el("div", { class: "sh-chat-empty" });
  empty.textContent = "Ask a question about this study tool. Your chat stays private to your account.";
  logEl.appendChild(empty);

  var input = el("textarea", {
    rows: "2",
    maxlength: "16000",
    placeholder: "Ask a question…",
  });
  var sendBtn = el("button", { type: "submit" });
  sendBtn.textContent = "Send";
  var form = el("form", { class: "sh-chat-form" }, [input, sendBtn]);

  var panel = el("div", { class: "sh-chat-panel", hidden: "hidden", role: "dialog", "aria-label": "Ask" }, [
    header,
    logEl,
    form,
  ]);

  var abortCtl = null;
  var loaded = false;

  function setEmptyVisible() {
    var has = logEl.querySelector(".sh-chat-msg");
    empty.hidden = Boolean(has);
    if (!has && empty.parentNode !== logEl) logEl.appendChild(empty);
  }

  function addMessage(role, text, asMarkdown) {
    var msg = el("div", { class: "sh-chat-msg " + role });
    if (role === "assistant" && asMarkdown) {
      msg.innerHTML = renderMarkdown(text);
    } else {
      msg.textContent = text;
    }
    logEl.appendChild(msg);
    setEmptyVisible();
    logEl.scrollTop = logEl.scrollHeight;
    return msg;
  }

  function setBusy(busy) {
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

  async function loadHistory() {
    var resp = await fetch("/api/chat/" + encodeURIComponent(toolId) + "/history", {
      credentials: "same-origin",
    });
    if (!resp.ok) return;
    var data = await resp.json();
    (data.messages || []).forEach(function (item) {
      if (item.role === "user") addMessage("user", item.content, false);
      else if (item.role === "assistant") addMessage("assistant", item.content, true);
    });
    setEmptyVisible();
  }

  function openPanel() {
    panel.hidden = false;
    button.hidden = true;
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
  }

  async function clearHistory() {
    var resp = await fetch("/api/chat/" + encodeURIComponent(toolId) + "/history", {
      method: "DELETE",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
    });
    if (!resp.ok) return;
    Array.prototype.slice.call(logEl.querySelectorAll(".sh-chat-msg")).forEach(function (node) {
      node.remove();
    });
    setEmptyVisible();
  }

  async function readError(resp) {
    var ctype = resp.headers.get("content-type") || "";
    if (ctype.indexOf("application/json") !== -1) {
      try {
        var data = await resp.json();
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
    abortCtl = new AbortController();
    setBusy(true);
    try {
      var resp = await fetch("/api/chat/" + encodeURIComponent(toolId), {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        signal: abortCtl.signal,
        body: JSON.stringify({
          message: text,
          page: {
            title: document.title || "",
            url: location.pathname + location.search,
            text: visiblePageText(),
          },
        }),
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
            bubble.innerHTML = renderMarkdown(assembled);
            logEl.scrollTop = logEl.scrollHeight;
          } else if (ev.t === "error") {
            bubble.className = "sh-chat-msg error";
            bubble.textContent = ev.d || "The tutor ran into a problem.";
          }
        });
      }
      if (!assembled && bubble.className.indexOf("error") === -1) {
        bubble.className = "sh-chat-msg error";
        bubble.textContent = "No reply came back. Please try again.";
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        if (!assembled) {
          bubble.className = "sh-chat-msg error";
          bubble.textContent = "Stopped.";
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
    sendMessage(text);
  });
  input.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter" && !ev.shiftKey) {
      ev.preventDefault();
      form.requestSubmit();
    }
  });

  function attach() {
    document.body.appendChild(button);
    document.body.appendChild(panel);
  }
  if (document.body) attach();
  else document.addEventListener("DOMContentLoaded", attach);
})();
