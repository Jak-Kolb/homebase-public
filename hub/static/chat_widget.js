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

  // Unconfigured banner: shown only until Ask has a model configured.
  var setupBannerText = el("p", { class: "sh-chat-setup-text" });
  var setupBannerBtn = el("button", {
    type: "button",
    class: "sh-chat-setup-btn",
    text: "Set up personal chatbot",
    hidden: "hidden",
  });
  var setupBanner = el("div", {
    class: "sh-chat-setup-banner",
    hidden: "hidden",
    role: "region",
    "aria-label": "Personal chatbot setup",
  }, [setupBannerText, setupBannerBtn]);

  // Two-path personal chatbot wizard (Cloud API | Local Ollama), strict CSP (no inline handlers).
  var wizardBackBtn = el("button", { type: "button", class: "sh-chat-wiz-back", text: "Back" });
  var wizardHead = el("div", { class: "sh-chat-wiz-head" }, [
    el("strong", { text: "Set up personal chatbot" }),
    wizardBackBtn,
  ]);
  var tabCloudBtn = el("button", {
    type: "button",
    role: "tab",
    class: "sh-chat-wiz-tab active",
    "aria-selected": "true",
    text: "Cloud API",
  });
  var tabOllamaBtn = el("button", {
    type: "button",
    role: "tab",
    class: "sh-chat-wiz-tab",
    "aria-selected": "false",
    text: "Local Ollama",
  });
  var wizardTabs = el("div", { class: "sh-chat-wiz-tabs", role: "tablist" }, [tabCloudBtn, tabOllamaBtn]);
  var wizardStatus = el("div", { class: "sh-chat-wiz-status", hidden: "hidden", role: "status" });

  // Cloud API tab controls
  var cloudProviderSel = el("select", { class: "sh-chat-wiz-input", "aria-label": "Cloud provider" });
  [
    ["openai", "OpenAI"],
    ["anthropic", "Anthropic (Claude)"],
    ["gemini", "Google (Gemini)"],
    ["xai", "xAI (Grok)"],
    ["custom", "Custom OpenAI-compatible URL"],
  ].forEach(function (pair) {
    cloudProviderSel.appendChild(el("option", { value: pair[0], text: pair[1] }));
  });
  var cloudUrlInput = el("input", {
    type: "url",
    class: "sh-chat-wiz-input",
    placeholder: "https://api.example.com/v1/",
    autocomplete: "off",
    spellcheck: "false",
  });
  var cloudUrlField = el("label", { class: "sh-chat-wiz-field", hidden: "hidden" }, [
    el("span", { text: "OpenAI-compatible base URL" }),
    cloudUrlInput,
  ]);
  var cloudKeyInput = el("input", {
    type: "password",
    class: "sh-chat-wiz-input",
    placeholder: "Paste API key",
    autocomplete: "off",
    spellcheck: "false",
  });
  var cloudTestBtn = el("button", {
    type: "button",
    class: "sh-chat-wiz-secondary",
    text: "Test key & load models",
  });
  var cloudModelSel = el("select", {
    class: "sh-chat-wiz-input",
    "aria-label": "Model",
    disabled: "disabled",
  }, [el("option", { value: "", text: "Test your key to load models" })]);
  var cloudDisclosureText = el("p", {
    class: "sh-chat-disclosure-text",
    text: "When you enable a cloud model, your questions and matching passages from your study notes are sent to that provider's servers.",
  });
  var cloudDisclosureCheck = el("input", { type: "checkbox" });
  var cloudDisclosureBox = el("div", { class: "sh-chat-disclosure" }, [
    cloudDisclosureText,
    el("label", { class: "sh-chat-disclosure-check" }, [
      cloudDisclosureCheck,
      el("span", { text: "I understand and want to enable this cloud provider" }),
    ]),
  ]);
  var cloudSaveBtn = el("button", {
    type: "button",
    class: "sh-chat-wiz-primary",
    text: "Save & enable",
    disabled: "disabled",
  });
  var cloudPane = el("div", { class: "sh-chat-wiz-pane" }, [
    el("label", { class: "sh-chat-wiz-field" }, [el("span", { text: "Provider" }), cloudProviderSel]),
    cloudUrlField,
    el("label", { class: "sh-chat-wiz-field" }, [el("span", { text: "API key" }), cloudKeyInput]),
    el("div", { class: "sh-chat-wiz-actions" }, [cloudTestBtn]),
    el("label", { class: "sh-chat-wiz-field" }, [el("span", { text: "Model" }), cloudModelSel]),
    cloudDisclosureBox,
    el("div", { class: "sh-chat-wiz-actions" }, [cloudSaveBtn]),
  ]);

  // Local Ollama tab controls
  var ollamaHwBox = el("div", { class: "sh-chat-hw" });
  var ollamaStateBox = el("div", { class: "sh-chat-ollama-state" });
  var ollamaPullText = el("div", { class: "sh-chat-pull-text" });
  var ollamaPullBar = el("progress", { class: "sh-chat-pull-bar", max: "100", value: "0" });
  var ollamaPullBox = el("div", { class: "sh-chat-pull-progress", hidden: "hidden" }, [
    ollamaPullText,
    ollamaPullBar,
  ]);
  var ollamaModelsBox = el("div", { class: "sh-chat-model-list" });
  var ollamaPane = el("div", { class: "sh-chat-wiz-pane", hidden: "hidden" }, [
    ollamaHwBox,
    ollamaStateBox,
    ollamaPullBox,
    ollamaModelsBox,
  ]);

  var wizardEl = el("div", {
    class: "sh-chat-wizard",
    hidden: "hidden",
    role: "region",
    "aria-label": "Set up personal chatbot",
  }, [wizardHead, wizardTabs, wizardStatus, cloudPane, ollamaPane]);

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
  }, [handle, header, logEl, wizardEl, setupBanner, notice, form]);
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
    if (!chatOff && askConfigured) {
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
  var askConfigured = true;
  var canSetupAsk = false;
  var wizardOpen = false;
  var cloudIsCloud = true;
  var cloudModelsLoaded = false;
  var wizardBusy = false;

  function setWizardStatus(msg, isError) {
    if (!msg) {
      wizardStatus.hidden = true;
      wizardStatus.textContent = "";
      wizardStatus.classList.remove("error");
      return;
    }
    wizardStatus.hidden = false;
    wizardStatus.textContent = msg;
    wizardStatus.classList.toggle("error", Boolean(isError));
  }

  function syncCloudSaveEnabled() {
    var okModel = cloudModelsLoaded && Boolean(cloudModelSel.value);
    var okDisclosure = !cloudIsCloud || cloudDisclosureCheck.checked;
    cloudSaveBtn.disabled = wizardBusy || !okModel || !okDisclosure;
  }

  function setWizardTab(tab) {
    var isCloud = tab === "cloud";
    tabCloudBtn.classList.toggle("active", isCloud);
    tabCloudBtn.setAttribute("aria-selected", isCloud ? "true" : "false");
    tabOllamaBtn.classList.toggle("active", !isCloud);
    tabOllamaBtn.setAttribute("aria-selected", !isCloud ? "true" : "false");
    cloudPane.hidden = !isCloud;
    ollamaPane.hidden = isCloud;
    setWizardStatus("", false);
  }

  function closeWizard() {
    wizardOpen = false;
    wizardEl.hidden = true;
    logEl.hidden = false;
    form.hidden = false;
    cloudKeyInput.value = "";
    ollamaPullBox.hidden = true;
    setWizardStatus("", false);
    if (!askConfigured && !chatOff) {
      setupBanner.hidden = false;
    }
  }

  function setAskConfigured(configured, canSetup, bannerMsg) {
    askConfigured = Boolean(configured);
    if (typeof canSetup === "boolean") canSetupAsk = canSetup;
    if (askConfigured) {
      setupBanner.hidden = true;
      if (wizardOpen) closeWizard();
      if (!chatOff) {
        input.disabled = false;
        sendBtn.disabled = false;
        updateMode();
      }
      if (bannerMsg) {
        notice.hidden = false;
        notice.textContent = bannerMsg;
      }
    } else {
      setupBannerText.textContent = canSetupAsk
        ? "No personal chatbot is set up yet."
        : "Ask is not set up on this hub yet. Ask the hub owner to configure a model.";
      setupBannerBtn.hidden = !canSetupAsk;
      setupBanner.hidden = wizardOpen || chatOff;
      if (!chatOff) {
        input.disabled = true;
        sendBtn.disabled = true;
        input.placeholder = "Set up a personal chatbot to use Ask.";
      }
    }
  }

  function renderOllamaStatus(statusData) {
    var hw = statusData.hardware || {};
    var ollama = statusData.ollama || {};
    var recs = Array.isArray(statusData.recommended_models) ? statusData.recommended_models : [];

    var hwSummary = hw.vendor === "cpu"
      ? "Detected: CPU only" + (hw.ram_gb ? " (" + hw.ram_gb + " GB RAM)" : "")
      : "Detected: " + (hw.gpu_name || "GPU") + (hw.vram_gb ? " (" + hw.vram_gb + " GB usable VRAM)" : "");
    var hwChildren = [el("div", { class: "sh-chat-hw-title", text: hwSummary })];
    if (hw.note) hwChildren.push(el("div", { class: "sh-chat-hw-note", text: hw.note }));
    ollamaHwBox.replaceChildren.apply(ollamaHwBox, hwChildren);

    var recheckBtn = el("button", {
      type: "button",
      class: "sh-chat-wiz-secondary",
      text: ollama.running ? "Refresh" : "Re-check",
    });
    recheckBtn.addEventListener("click", function () {
      refreshWizardStatus();
    });

    var manage = ollama.manage || {};
    if (ollama.running) {
      ollamaStateBox.replaceChildren(
        el("div", { class: "sh-chat-ollama-row" }, [
          el("span", { text: "Ollama is running on this machine." }),
          recheckBtn,
        ])
      );
    } else if (manage.can_install) {
      var installBtn = el("button", { type: "button", class: "sh-chat-wiz-primary", text: "Install Ollama" });
      installBtn.addEventListener("click", function () { offerOllamaInstall(false); });
      ollamaStateBox.replaceChildren(
        el("div", { class: "sh-chat-ollama-row" }, [
          el("span", { text: "Ollama runs models on this machine. It isn't installed yet." }),
          installBtn,
        ]),
        el("p", { class: "sh-chat-hw-note", text: "It installs for your user in " + manage.folder +
          " and runs in the background, reachable from this machine only. No administrator password is needed. " +
          "Prefer Ollama's own system-wide installer? Run it in a terminal: " + manage.system_command +
          ", then click Re-check." }),
        el("div", { class: "sh-chat-ollama-row" }, [recheckBtn])
      );
    } else {
      var list = el("ol", { class: "sh-chat-install-steps" });
      (ollama.install_steps || []).forEach(function (step) {
        list.appendChild(el("li", { text: step }));
      });
      var stateText = manage.managed === "ours" ? "Ollama (installed by homebase) isn't answering yet."
        : ollama.installed ? "Ollama is installed, but not running." : "Ollama was not found on this machine.";
      ollamaStateBox.replaceChildren(
        el("div", { class: "sh-chat-ollama-row" }, [el("span", { text: stateText }), recheckBtn]),
        manage.reason ? el("p", { class: "sh-chat-hw-note", text: manage.reason }) : list
      );
    }
    if (manage.can_upgrade) {
      var upgradeBtn = el("button", { type: "button", class: "sh-chat-wiz-secondary", text: "Upgrade Ollama" });
      var removeBtn = el("button", { type: "button", class: "sh-chat-wiz-secondary", text: "Uninstall" });
      upgradeBtn.addEventListener("click", function () { offerOllamaInstall(true); });
      removeBtn.addEventListener("click", function () { uninstallOllama(manage); });
      ollamaStateBox.appendChild(el("div", { class: "sh-chat-ollama-row" }, [
        el("span", { class: "sh-chat-hw-note", text: "Installed by homebase in " + manage.folder + "." }),
        upgradeBtn, removeBtn,
      ]));
    }

    ollamaModelsBox.replaceChildren();
    if (!recs.length) {
      ollamaModelsBox.appendChild(el("p", { class: "sh-chat-hw-note", text: "No local models fit the detected memory." }));
      return;
    }
    recs.forEach(function (m) {
      var btn = el("button", {
        type: "button",
        class: m.installed ? "sh-chat-wiz-primary" : "sh-chat-wiz-secondary",
        text: m.installed ? "Use model" : "Pull & enable",
      });
      if (!ollama.running || wizardBusy) btn.disabled = true;
      btn.addEventListener("click", function () {
        if (m.installed) selectOllamaModel(m.id);
        else pullOllamaModel(m.id);
      });
      var card = el("div", { class: "sh-chat-model-card" }, [
        el("div", { class: "sh-chat-model-head" }, [
          el("strong", { text: m.label + " (" + m.size_gb + " GB)" }),
          el("code", { text: m.id }),
        ]),
        el("div", { class: "sh-chat-model-meta", text: "Context: " + m.recommended_context }),
        el("div", { class: "sh-chat-model-notes", text: m.notes }),
        el("div", { class: "sh-chat-model-act" }, [btn]),
      ]);
      ollamaModelsBox.appendChild(card);
    });
  }

  async function refreshWizardStatus() {
    setWizardStatus("Checking local hardware and Ollama…", false);
    try {
      var resp = await fetch("/api/chat/setup/status", { credentials: "same-origin" });
      if (!resp.ok) {
        setWizardStatus(await resp.text() || "Could not load chatbot setup status.", true);
        return;
      }
      var data = await resp.json();
      if (data.disclosure) cloudDisclosureText.textContent = data.disclosure;
      if (Array.isArray(data.providers) && data.providers.length) {
        var cur = cloudProviderSel.value || data.providers[0].id;
        cloudProviderSel.replaceChildren();
        data.providers.forEach(function (p) {
          cloudProviderSel.appendChild(el("option", { value: p.id, text: p.label }));
        });
        cloudProviderSel.value = cur;
      }
      cloudUrlField.hidden = cloudProviderSel.value !== "custom";
      renderOllamaStatus(data);
      setWizardStatus("", false);
    } catch (_) {
      setWizardStatus("Could not check setup status.", true);
    }
  }

  function openWizard() {
    wizardOpen = true;
    logEl.hidden = true;
    setupBanner.hidden = true;
    form.hidden = true;
    wizardEl.hidden = false;
    cloudModelsLoaded = false;
    cloudModelSel.disabled = true;
    cloudModelSel.replaceChildren(el("option", { value: "", text: "Test your key to load models" }));
    cloudDisclosureCheck.checked = false;
    cloudIsCloud = true;
    cloudDisclosureBox.hidden = false;
    syncCloudSaveEnabled();
    setWizardTab("cloud");
    refreshWizardStatus();
  }

  async function testCloudKey() {
    wizardBusy = true;
    cloudTestBtn.disabled = true;
    syncCloudSaveEnabled();
    setWizardStatus("Testing connection and loading models…", false);
    try {
      var payload = {
        provider: cloudProviderSel.value,
        api_key: cloudKeyInput.value.trim(),
      };
      if (payload.provider === "custom") payload.base_url = cloudUrlInput.value.trim();
      var resp = await fetch("/api/chat/setup/cloud/test", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) {
        cloudModelsLoaded = false;
        cloudModelSel.disabled = true;
        setWizardStatus((await resp.text()) || "Could not verify API key.", true);
        return;
      }
      var data = await resp.json();
      cloudModelSel.replaceChildren();
      (data.models || []).forEach(function (id) {
        cloudModelSel.appendChild(el("option", { value: id, text: id }));
      });
      if (data.default_model) cloudModelSel.value = data.default_model;
      cloudModelSel.disabled = !(data.models && data.models.length);
      cloudModelsLoaded = Boolean(data.models && data.models.length);
      cloudIsCloud = data.is_cloud !== false;
      cloudDisclosureBox.hidden = !cloudIsCloud;
      if (data.disclosure) cloudDisclosureText.textContent = data.disclosure;
      setWizardStatus("Loaded " + (data.models || []).length + " model(s). Pick one and enable below.", false);
    } catch (_) {
      setWizardStatus("Could not reach the hub to test your key.", true);
    } finally {
      wizardBusy = false;
      cloudTestBtn.disabled = false;
      syncCloudSaveEnabled();
    }
  }

  async function saveCloudSetup() {
    wizardBusy = true;
    syncCloudSaveEnabled();
    setWizardStatus("Saving chatbot settings…", false);
    try {
      var payload = {
        provider: cloudProviderSel.value,
        api_key: cloudKeyInput.value.trim(),
        model: cloudModelSel.value,
        disclosure_accepted: cloudIsCloud ? Boolean(cloudDisclosureCheck.checked) : false,
      };
      if (payload.provider === "custom") payload.base_url = cloudUrlInput.value.trim();
      var resp = await fetch("/api/chat/setup/cloud", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (!resp.ok) {
        setWizardStatus((await resp.text()) || "Could not save settings.", true);
        return;
      }
      var data = await resp.json();
      setAskConfigured(true, true, "Personal chatbot ready (" + (data.model || payload.model) + ").");
      input.focus();
    } catch (_) {
      setWizardStatus("Could not save chatbot settings.", true);
    } finally {
      wizardBusy = false;
      syncCloudSaveEnabled();
    }
  }

  async function selectOllamaModel(modelId) {
    wizardBusy = true;
    setWizardStatus("Enabling " + modelId + "…", false);
    try {
      var resp = await fetch("/api/chat/setup/ollama/select", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: modelId }),
      });
      if (!resp.ok) {
        setWizardStatus((await resp.text()) || "Could not enable model.", true);
        return;
      }
      setAskConfigured(true, true, "Local chatbot ready (" + modelId + ").");
      input.focus();
    } catch (_) {
      setWizardStatus("Could not enable local model.", true);
    } finally {
      wizardBusy = false;
    }
  }

  function formatBytes(n) {
    if (typeof n !== "number") return "size unknown";
    return n >= 1e9 ? (n / 1e9).toFixed(1) + " GB" : Math.max(1, Math.round(n / 1e6)) + " MB";
  }

  async function offerOllamaInstall(upgrade) {
    if (wizardBusy) return;
    setWizardStatus("Checking the Ollama download…", false);
    var info;
    try {
      var resp = await fetch("/api/ollama/install", { credentials: "same-origin" });
      info = await resp.json().catch(function () { return {}; });
      if (!resp.ok) { setWizardStatus(info.error || "Couldn't check the Ollama download.", true); return; }
    } catch (_) {
      setWizardStatus("Couldn't reach homebase.", true);
      return;
    }
    setWizardStatus("", false);
    var go = el("button", { type: "button", class: "sh-chat-wiz-primary",
      text: upgrade ? "Download and upgrade" : "Download and install" });
    var cancel = el("button", { type: "button", class: "sh-chat-wiz-secondary", text: "Cancel" });
    var box = el("div", { class: "sh-chat-install-confirm" }, [
      el("p", { text: (upgrade ? "Upgrade Ollama: download " : "Install Ollama: download ") + formatBytes(info.size) +
        " from " + info.url + " into " + info.folder + ". It runs in the background for your user, on this machine " +
        "only. Models are downloaded separately, and each one's size is shown before it is." }),
      el("div", { class: "sh-chat-ollama-row" }, [go, cancel]),
    ]);
    cancel.addEventListener("click", function () { box.remove(); });
    go.addEventListener("click", function () { box.remove(); runOllamaInstall(upgrade); });
    ollamaStateBox.appendChild(box);
    box.scrollIntoView({ block: "nearest" });
    go.focus();
  }

  async function runOllamaInstall(upgrade) {
    wizardBusy = true;
    setWizardStatus("", false);
    ollamaPullBox.hidden = false;
    ollamaPullText.textContent = "Starting the download…";
    ollamaPullBar.removeAttribute("value");
    var finished = false;
    var STAGES = { verify: "Checking the download…", unpack: "Unpacking…", service: "Starting the Ollama service…" };
    try {
      var resp = await fetch("/api/ollama/install", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ upgrade: Boolean(upgrade) }),
      });
      if (!resp.ok || !resp.body) {
        var err = await resp.json().catch(function () { return {}; });
        setWizardStatus(err.error || "Couldn't start installing Ollama.", true);
        return;
      }
      var reader = resp.body.getReader();
      var decoder = new TextDecoder();
      var buf = "";
      var handleLine = function (line) {
        if (!line.trim()) return;
        var ev;
        try { ev = JSON.parse(line); } catch (_) { return; }
        if (ev.stage === "download") {
          if (typeof ev.percent === "number") {
            ollamaPullBar.value = ev.percent;
            ollamaPullText.textContent = "Downloading Ollama (" + ev.percent + "% of " + formatBytes(ev.total) + ")";
          } else {
            ollamaPullText.textContent = "Downloading Ollama (" + formatBytes(ev.completed) + ")";
          }
        } else if (STAGES[ev.stage]) {
          ollamaPullBar.removeAttribute("value");
          ollamaPullText.textContent = STAGES[ev.stage];
        } else if (ev.stage === "done") {
          finished = true;
          setWizardStatus("Ollama " + (ev.version || "") + " is running. Pick a model below.", false);
        } else if (ev.stage === "error") {
          setWizardStatus(ev.error || "Installing Ollama failed.", true);
        }
      };
      while (true) {
        var step = await reader.read();
        if (step.done) break;
        buf += decoder.decode(step.value, { stream: true });
        var lines = buf.split("\n");
        buf = lines.pop();
        lines.forEach(handleLine);
      }
      buf += decoder.decode();
      if (buf.trim()) handleLine(buf);
    } catch (_) {
      setWizardStatus("Lost connection while installing Ollama.", true);
    } finally {
      wizardBusy = false;
      ollamaPullBox.hidden = true;
      if (wizardOpen) refreshWizardStatus().then(function () {
        if (finished) setWizardStatus("Ollama is running. Pick a model below.", false);
      });
    }
  }

  async function uninstallOllama(manage) {
    if (wizardBusy || !window.confirm("Uninstall Ollama? Its background service stops and " + manage.folder +
      " is removed. Ask stops working until you set up a chatbot again.")) return;
    var deleteModels = window.confirm("Also delete the downloaded models in " + manage.models +
      "? Cancel keeps them, so a reinstall doesn't download them again.");
    wizardBusy = true;
    try {
      var resp = await fetch("/api/ollama/uninstall", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ delete_models: deleteModels }),
      });
      var data = await resp.json().catch(function () { return {}; });
      setWizardStatus(resp.ok ? "Ollama was uninstalled" + (deleteModels ? ", with its models." : "; its models were kept.")
        : (data.error || "Uninstalling failed."), !resp.ok);
    } catch (_) {
      setWizardStatus("Couldn't reach homebase.", true);
    } finally {
      wizardBusy = false;
      if (wizardOpen) refreshWizardStatus();
    }
  }

  async function pullOllamaModel(modelId) {
    wizardBusy = true;
    setWizardStatus("", false);
    ollamaPullBox.hidden = false;
    ollamaPullText.textContent = "Starting pull for " + modelId + "…";
    ollamaPullBar.removeAttribute("value");
    Array.prototype.slice.call(ollamaModelsBox.querySelectorAll("button")).forEach(function (b) {
      b.disabled = true;
    });
    try {
      var resp = await fetch("/api/chat/setup/ollama/pull", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model: modelId }),
      });
      if (!resp.ok || !resp.body) {
        setWizardStatus((await resp.text()) || "Could not start Ollama pull.", true);
        return;
      }
      var reader = resp.body.getReader();
      var decoder = new TextDecoder();
      var buf = "";
      var finished = false;
      var handleLine = function (line) {
        if (!line.trim()) return;
        var ev;
        try { ev = JSON.parse(line); } catch (_) { return; }
        if (ev.t === "progress") {
          if (typeof ev.percent === "number") {
            ollamaPullBar.value = ev.percent;
            ollamaPullText.textContent = (ev.status || "Pulling") + " (" + ev.percent + "%)";
          } else {
            ollamaPullBar.removeAttribute("value");
            ollamaPullText.textContent = ev.status || "Pulling…";
          }
        } else if (ev.t === "done") {
          finished = true;
          setAskConfigured(true, true, "Local chatbot ready (" + (ev.model || modelId) + ").");
          input.focus();
        } else if (ev.t === "error") {
          setWizardStatus(ev.error || "Pull failed.", true);
        }
      };
      while (true) {
        var step = await reader.read();
        if (step.done) break;
        buf += decoder.decode(step.value, { stream: true });
        var lines = buf.split("\n");
        buf = lines.pop();
        lines.forEach(handleLine);
      }
      buf += decoder.decode();
      if (buf.trim()) handleLine(buf);
      if (!finished && wizardOpen) {
        refreshWizardStatus();
      }
    } catch (_) {
      setWizardStatus("Lost connection while pulling model.", true);
    } finally {
      wizardBusy = false;
      ollamaPullBox.hidden = true;
    }
  }

  function setChatOff(message) {
    chatOff = true;
    setupBanner.hidden = true;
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
    if (chatOff || !askConfigured) {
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
    } else if (data.configured === false) {
      setAskConfigured(false, Boolean(data.can_setup));
    } else {
      setAskConfigured(true, Boolean(data.can_setup));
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
        } else if (data && data.unconfigured) {
          setAskConfigured(false, Boolean(data.can_setup));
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
    if (!chatOff) notice.hidden = true;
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
  setupBannerBtn.addEventListener("click", openWizard);
  wizardBackBtn.addEventListener("click", closeWizard);
  tabCloudBtn.addEventListener("click", function () { setWizardTab("cloud"); });
  tabOllamaBtn.addEventListener("click", function () { setWizardTab("ollama"); });
  cloudProviderSel.addEventListener("change", function () {
    cloudUrlField.hidden = cloudProviderSel.value !== "custom";
    cloudModelsLoaded = false;
    cloudModelSel.disabled = true;
    cloudModelSel.replaceChildren(el("option", { value: "", text: "Test your key to load models" }));
    cloudIsCloud = true;
    cloudDisclosureBox.hidden = false;
    syncCloudSaveEnabled();
  });
  cloudTestBtn.addEventListener("click", testCloudKey);
  cloudModelSel.addEventListener("change", syncCloudSaveEnabled);
  cloudDisclosureCheck.addEventListener("change", syncCloudSaveEnabled);
  cloudSaveBtn.addEventListener("click", saveCloudSetup);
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
