/* Notes library page: list, upload, view, edit, search, trash.
   Views are picked by the URL hash so the back button works on a phone:
   ""  library, "#view=<path>", "#edit=<path>", "#new=<subject>". */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  // Every account sees only its own library, admins too. Copying or moving one's own materials to
  // another account is admin-only; the server enforces all of it.
  var READER = document.body.classList.contains("reader");
  var ADMIN = !READER;
  var myLibrary = "";  // "" = the hub owner's library, else "@<username>"
  var shareTargets = null;
  var views = { library: $("libraryView"), note: $("noteView"), edit: $("editView") };
  var library = [];
  var sharedItems = [];
  var editing = null;
  var newSharedFolder = null;
  var lastViewedSubject = "";
  var lastUsedSubject = "";
  try { lastUsedSubject = localStorage.getItem("homebase.last-subject") || ""; } catch (err) {}

  var SUBJECT_RE = /^[A-Za-z0-9][A-Za-z0-9 _.&()+-]{0,63}$/;
  var SUBJECT_ERROR = "Folder names use letters, digits, spaces and . _ - & ( ) +, up to 64 characters.";
  var ACCEPT = {
    ".md": 1, ".markdown": 1, ".txt": 1, ".text": 1, ".pdf": 1,
    ".docx": 1, ".doc": 1, ".pptx": 1, ".ppt": 1, ".xlsx": 1, ".xls": 1,
    ".csv": 1, ".tsv": 1, ".html": 1, ".htm": 1, ".rtf": 1,
    ".odt": 1, ".odp": 1, ".ods": 1,
    ".png": 1, ".jpg": 1, ".jpeg": 1, ".webp": 1, ".heic": 1, ".heif": 1,
    ".gif": 1, ".tif": 1, ".tiff": 1, ".svg": 1,
    ".json": 1, ".jsonl": 1, ".ipynb": 1, ".py": 1, ".pyi": 1,
    ".js": 1, ".jsx": 1, ".ts": 1, ".tsx": 1, ".mjs": 1, ".cjs": 1,
    ".css": 1, ".scss": 1, ".xml": 1, ".yml": 1, ".yaml": 1, ".toml": 1,
    ".ini": 1, ".cfg": 1, ".conf": 1, ".sh": 1, ".bash": 1, ".sql": 1,
    ".r": 1, ".tex": 1, ".bib": 1, ".c": 1, ".h": 1, ".cpp": 1, ".java": 1,
    ".go": 1, ".rs": 1, ".rb": 1, ".mdx": 1, ".rst": 1, ".log": 1
  };
  var REJECTED = {
    ".exe": "executable", ".dll": "executable", ".so": "executable",
    ".dylib": "executable", ".bin": "executable", ".msi": "executable",
    ".bat": "executable", ".cmd": "executable", ".com": "executable",
    ".scr": "executable", ".apk": "executable", ".deb": "executable",
    ".rpm": "executable", ".dmg": "executable",
    ".zip": "archive", ".tar": "archive", ".gz": "archive", ".tgz": "archive",
    ".bz2": "archive", ".xz": "archive", ".7z": "archive", ".rar": "archive",
    ".iso": "archive"
  };
  var pollTimer = null;
  var viewingPdf = null;  // path of the PDF open in the viewer, so status polls don't reload it

  function esc(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function enc(path) { return encodeURIComponent(path); }
  function size(n) {
    if (n < 1024) return n + " B";
    if (n < 1048576) return Math.round(n / 1024) + " KB";
    return (n / 1048576).toFixed(1) + " MB";
  }
  function date(iso) {
    return new Date(iso).toLocaleDateString(undefined, { month: "short", day: "numeric", year: new Date(iso).getFullYear() === new Date().getFullYear() ? undefined : "numeric" });
  }
  function status(el, text, kind) {
    el.textContent = text || "";
    el.className = "status" + (kind ? " " + kind : "");
  }
  function ext(name) {
    var i = String(name || "").lastIndexOf(".");
    return i >= 0 ? name.slice(i).toLowerCase() : "";
  }

  async function api(path, opts) {
    var res = await fetch(path, Object.assign({ credentials: "same-origin" }, opts || {}));
    var body = await res.json().catch(function () { return {}; });
    if (!res.ok) throw new Error(body.error || (body.errors || []).join("; ") || "Request failed (HTTP " + res.status + ")");
    return body;
  }

  function rememberSubject(name) {
    if (!name) return;
    lastUsedSubject = name;
    try { localStorage.setItem("homebase.last-subject", name); } catch (err) {}
  }

  // Subjects of the account's own library: where uploads and new notes go.
  function subjectNames() {
    return library.filter(function (s) { return s.mine; }).map(function (s) { return s.name; });
  }

  // Search picker entries: subject names as the server keys them (one per name).
  function searchSubjectKeys() {
    var seen = {};
    return library.map(function (s) { return s.key || s.name; }).filter(function (key) {
      var k = key.toLowerCase();
      if (seen[k]) return false;
      seen[k] = true;
      return true;
    });
  }

  function currentSubject() {
    return $("uploadSubject").value.trim();
  }

  // Markdown without running anything in it: raw HTML shows as text,
  // images are dropped, and only http(s) links become links.
  var md = null;
  if (typeof marked !== "undefined" && marked.Marked) {
    md = new marked.Marked({ gfm: true });
    md.use({
      renderer: {
        html: function (token) { return esc(token && token.text ? token.text : ""); },
        image: function (token) { return esc(token && token.text ? token.text : ""); },
        link: function (token) {
          if (token && /^https?:\/\//i.test(token.href)) return false;
          return this.parser.parseInline(token && token.tokens ? token.tokens : []);
        },
      },
    });
  }

  // Second line of defense for rendered Markdown: parse inertly (nothing runs), keep only
  // plain formatting tags, and keep only http(s) links. Returns nodes, not an HTML string.
  var SAFE_TAGS = /^(A|P|BR|HR|H[1-6]|UL|OL|LI|STRONG|EM|B|I|DEL|S|CODE|PRE|BLOCKQUOTE|TABLE|THEAD|TBODY|TR|TH|TD|INPUT|SPAN|SUP|SUB)$/;
  function safeMarkdown(text) {
    var doc = new DOMParser().parseFromString("<!doctype html><body>" + md.parse(text) + "</body>", "text/html");
    (function clean(node) {
      Array.prototype.slice.call(node.children).forEach(function (el) {
        var tag = el.tagName;
        if (!SAFE_TAGS.test(tag) || (tag === "INPUT" && el.getAttribute("type") !== "checkbox")) {
          el.replaceWith(doc.createTextNode(tag === "INPUT" ? "" : el.textContent));
          return;
        }
        Array.prototype.slice.call(el.attributes).forEach(function (a) {
          var n = a.name;
          var keep = (n === "href" && tag === "A" && /^https?:\/\//i.test(a.value)) || n === "title" || n === "align" ||
            (n === "start" && tag === "OL") || (tag === "INPUT" && (n === "type" || n === "checked" || n === "disabled")) ||
            (n === "class" && /^language-[\w+-]+$/.test(a.value));
          if (!keep) el.removeAttribute(n);
        });
        if (tag === "INPUT") el.disabled = true;
        if (tag === "A" && el.hasAttribute("href")) { el.target = "_blank"; el.rel = "noopener noreferrer nofollow"; }
        clean(el);
      });
    })(doc.body);
    var frag = document.createDocumentFragment();
    while (doc.body.firstChild) frag.append(document.adoptNode(doc.body.firstChild));
    return frag;
  }

  // Agent text view: Formatted (rendered Markdown, the default) or Raw; the choice is remembered.
  var AGENT_MODE_KEY = "homebase.agentText";
  var agentNote = null;
  function agentMode() {
    try { return localStorage.getItem(AGENT_MODE_KEY) === "raw" ? "raw" : "formatted"; } catch (err) { return "formatted"; }
  }

  // ------------------------------------------------------------- library

  function collabSharedFolders() {
    return sharedItems.filter(function (item) { return item.kind === "folder" && item.access === "edit"; });
  }

  function accessLabel(access) {
    return access === "edit" ? "Collaborative" : "View only";
  }

  function closeMenus(except) {
    document.querySelectorAll("details.more[open]").forEach(function (d) {
      if (d !== except) d.removeAttribute("open");
    });
  }

  async function loadLibrary() {
    var data = await api("/api/notes");
    library = data.subjects || [];
    sharedItems = data.shared || [];
    myLibrary = data.library || "";
    fillSubjectSelect();
    var select = $("searchSubject");
    var current = select.value;
    select.innerHTML = '<option value="">All folders</option>' + searchSubjectKeys().map(function (name) {
      return "<option>" + esc(name) + "</option>";
    }).join("");
    select.value = current;
    $("subjectList").innerHTML = subjectNames().map(function (name) {
      return '<option value="' + esc(name) + '">';
    }).join("");
    renderLibrary();
    renderShared();
    schedulePoll();
  }

  function schedulePoll() {
    if (pollTimer) clearTimeout(pollTimer);
    var pending = library.some(function (s) {
      return s.notes.some(function (n) { return n.index_status === "indexing"; });
    }) || sharedItems.some(function (item) {
      if (item.kind === "folder") return item.notes.some(function (n) { return n.index_status === "indexing"; });
      return item.note && item.note.index_status === "indexing";
    });
    if (pending) pollTimer = setTimeout(function () { loadLibrary().catch(function () {}); }, 2000);
  }

  function preferredSubject() {
    var names = subjectNames();
    var cur = $("uploadSubject").value;
    if (cur && cur.indexOf("shared:") === 0) {
      var sharedPath = cur.slice(7);
      if (collabSharedFolders().some(function (f) { return f.path === sharedPath; })) return cur;
    }
    var candidates = [cur, lastViewedSubject, lastUsedSubject];
    for (var i = 0; i < candidates.length; i++) {
      var want = (candidates[i] || "").toLowerCase();
      if (!want) continue;
      for (var j = 0; j < names.length; j++) {
        if (names[j].toLowerCase() === want) return names[j];
      }
    }
    if (names.length) return names[0];
    var collab = collabSharedFolders();
    return collab.length ? "shared:" + collab[0].path : "";
  }

  function fillSubjectSelect() {
    var names = subjectNames();
    var collab = collabSharedFolders();
    var select = $("uploadSubject");
    var chosen = preferredSubject();
    var html = "";
    if (names.length && collab.length) {
      html += '<optgroup label="My folders">' + names.map(function (name) {
        return '<option value="' + esc(name) + '">' + esc(name) + "</option>";
      }).join("") + "</optgroup>";
      html += '<optgroup label="Shared with me (Collaborative)">' + collab.map(function (f) {
        return '<option value="shared:' + esc(f.path) + '">' + esc(f.name) + " (by " + esc(f.owner) + ")</option>";
      }).join("") + "</optgroup>";
    } else if (names.length) {
      html = names.map(function (name) {
        return '<option value="' + esc(name) + '">' + esc(name) + "</option>";
      }).join("");
    } else if (collab.length) {
      html = collab.map(function (f) {
        return '<option value="shared:' + esc(f.path) + '">' + esc(f.name) + " (by " + esc(f.owner) + ")</option>";
      }).join("");
    }
    select.innerHTML = html;
    select.value = chosen;
    updateSubjectUI();
  }

  function updateSubjectUI() {
    var has = subjectNames().length > 0 || collabSharedFolders().length > 0;
    $("subjectPicker").hidden = !has;
    $("noSubjectHint").hidden = has;
    $("uploadBtn").disabled = !has;
    if (!has) openNewSubject(true);
    else if (!$("newSubjectRow").hidden && !$("newSubjectName").value) closeNewSubject();
    updateUploadTarget();
  }

  function updateUploadTarget() {
    var name = currentSubject();
  }

  function openNewSubject(required) {
    $("newSubjectRow").hidden = false;
    $("newSubjectCancel").hidden = !!required;
    status($("newSubjectStatus"), "");
    if (!required) $("newSubjectName").focus();
  }

  function closeNewSubject() {
    if (!subjectNames().length && !collabSharedFolders().length) return;
    $("newSubjectRow").hidden = true;
    $("newSubjectName").value = "";
    status($("newSubjectStatus"), "");
  }

  function indexLabel(n) {
    var state = n.index_status || "ready";
    if (state === "ready") return "";
    if (state === "indexing") return '<span class="index indexing">indexing</span>';
    if (state === "needs_conversion") return '<span class="index needs_conversion">not indexed</span>';
    return '<span class="index failed">failed</span>';
  }

  function fileSubject(path) {
    var parts = path.split("/");
    if (parts[0].charAt(0) === "@") parts.shift();
    return parts[0];
  }

  function fileName(path) {
    var parts = path.split("/");
    if (parts[0].charAt(0) === "@") parts.shift();
    return parts.slice(1).join("/");
  }

  function dotsMenu(label, buttonsHtml) {
    return '<details class="more item-menu"><summary aria-label="' + esc(label) + '" title="' + esc(label) + '">⋯</summary>' +
      '<div class="more-menu">' + buttonsHtml + "</div></details>";
  }

  function ownNoteRow(n) {
    var sharedBadge = n.shared_count > 0
      ? ' <span class="share-badge shared">Shared' + (n.shared_count > 1 ? " (" + n.shared_count + ")" : "") + "</span>"
      : "";
    var menu = dotsMenu("Options for " + n.title,
      '<button type="button" data-action="share-open" data-path="' + esc(n.path) + '" data-label="Document: ' + esc(n.title) + '">Share…</button>' +
      '<button type="button" class="bad" data-action="trash" data-path="' + esc(n.path) + '" data-title="' + esc(n.title) + '">Delete</button>'
    );
    return '<li title="' + esc(fileName(n.path) + ", " + size(n.size)) + '">' +
      '<div class="note-row-main"><a href="#view=' + enc(n.path) + '">' + esc(n.title) + "</a>" + sharedBadge +
      '<span class="meta">' + esc(n.kind) + ", " + date(n.modified) + " " + indexLabel(n) + "</span></div>" +
      menu + "</li>";
  }

  function sharedNoteRow(n, extraMeta) {
    var menu = dotsMenu("Options for " + n.title,
      '<button type="button" data-action="copy-shared" data-path="' + esc(n.path) + '" data-label="' + esc(n.title) + '">Make a copy</button>'
    );
    var badge = ' <span class="share-badge ' + (n.access === "edit" ? "collab" : "view") + '">' + esc(accessLabel(n.access)) + "</span>";
    return '<li title="' + esc(fileName(n.path) + ", " + size(n.size)) + '">' +
      '<div class="note-row-main"><a href="#view=' + enc(n.path) + '">' + esc(n.title) + "</a>" + badge +
      '<span class="meta">' + (extraMeta ? esc(extraMeta) + " · " : "") + esc(n.kind) + ", " + date(n.modified) + " " + indexLabel(n) + "</span></div>" +
      menu + "</li>";
  }

  function renderLibrary() {
    var el = $("library");
    if (!library.length) {
      el.innerHTML = '<p class="empty">No folders yet. Upload a file or write a note to start one.</p>';
      return;
    }
    el.innerHTML = library.map(function (s) {
      var list = s.notes.length
        ? '<ul class="notes">' + s.notes.map(ownNoteRow).join("") + "</ul>"
        : '<p class="empty">No notes yet.</p>';
      var sharedBadge = s.shared_count > 0
        ? ' <span class="share-badge shared">Shared' + (s.shared_count > 1 ? " (" + s.shared_count + ")" : "") + "</span>"
        : "";
      var menu = dotsMenu("Options for folder " + s.name,
        '<button type="button" data-action="share-open" data-path="' + esc(s.path) + '" data-label="Folder: ' + esc(s.name) + '">Share…</button>' +
        '<button type="button" class="bad" data-action="delete-folder" data-subject="' + esc(s.name) + '" data-count="' + s.notes.length + '">Delete folder</button>'
      );
      return '<section class="subject"><div class="subject-head"><h2>' + esc(s.name) +
        ' <span class="count">' + s.notes.length + "</span>" + sharedBadge + "</h2>" + menu + "</div>" + list + "</section>";
    }).join("");
  }

  function renderShared() {
    var el = $("sharedWithMe");
    if (!sharedItems.length) {
      el.hidden = true;
      el.innerHTML = "";
      return;
    }
    el.hidden = false;
    var folders = sharedItems.filter(function (i) { return i.kind === "folder"; });
    var files = sharedItems.filter(function (i) { return i.kind === "file"; });
    var parts = ['<h2 class="shared-heading">Shared with me</h2>'];
    folders.forEach(function (f) {
      var list = f.notes.length
        ? '<ul class="notes">' + f.notes.map(function (n) { return sharedNoteRow(n, ""); }).join("") + "</ul>"
        : '<p class="empty">No notes in this shared folder yet.</p>';
      var menuBtns = '<button type="button" data-action="copy-shared" data-path="' + esc(f.path) + '" data-label="' + esc(f.name) + '">Make a copy</button>';
      if (f.access === "edit") {
        menuBtns = '<button type="button" data-action="new-in-shared" data-path="' + esc(f.path) + '">Write a note</button>' + menuBtns;
      }
      var menu = dotsMenu("Options for shared folder " + f.name, menuBtns);
      var badge = ' <span class="share-badge ' + (f.access === "edit" ? "collab" : "view") + '">' + esc(accessLabel(f.access)) + "</span>";
      parts.push(
        '<section class="subject shared-folder"><div class="subject-head"><h3>' + esc(f.name) +
        ' <span class="count">' + f.notes.length + "</span>" + badge +
        ' <span class="shared-by">by ' + esc(f.owner) + "</span></h3>" + menu + "</div>" + list + "</section>"
      );
    });
    if (files.length) {
      parts.push('<ul class="notes shared-files">' + files.map(function (f) {
        return sharedNoteRow(f.note, (f.folder ? f.folder + " · " : "") + "by " + f.owner);
      }).join("") + "</ul>");
    }
    el.innerHTML = parts.join("");
  }

  function exists(path) {
    var want = path.toLowerCase();
    return library.some(function (s) {
      return s.notes.some(function (n) { return n.path.toLowerCase() === want; });
    });
  }

  // ------------------------------------------------------------- views

  function show(name) {
    Object.keys(views).forEach(function (key) { views[key].hidden = key !== name; });
    if (name !== "note") closePdf();
    window.scrollTo(0, 0);
  }

  function closePdf() {
    document.body.classList.remove("pdf-open");
    viewingPdf = null;
    if (typeof window.homebaseClosePdf === "function") window.homebaseClosePdf();
  }

  function rawUrl(path, download, variant) {
    return "/api/notes/raw?path=" + enc(path) + (download ? "&download=1" : "") + (variant ? "&variant=" + variant : "");
  }

  function fallbackPdf(host, url, title) {
    host.innerHTML = "";
    var frame = document.createElement("iframe");
    frame.className = "pdf-frame";
    frame.src = url;
    frame.title = title || "PDF";
    host.append(frame);
  }

  function renderAgentText(note, into) {
    agentNote = note;
    into.innerHTML = "";
    var head = document.createElement("div");
    head.className = "agent-head";
    var heading = document.createElement("p");
    heading.className = "meta";
    heading.textContent = "Agent text (derived Markdown from the original " + (note.kind || "file") + ").";
    head.append(heading);
    var canFormat = !!(md && note.text && note.preview !== "text");
    var mode = canFormat ? agentMode() : "raw";
    if (canFormat) {
      var seg = document.createElement("div");
      seg.className = "seg";
      seg.setAttribute("role", "group");
      seg.setAttribute("aria-label", "Show agent text as");
      seg.innerHTML = ["formatted", "raw"].map(function (m) {
        return '<button type="button" class="small" data-action="agent-mode" data-mode="' + m + '" aria-pressed="' +
          (m === mode) + '">' + (m === "raw" ? "Raw" : "Formatted") + "</button>";
      }).join("");
      head.append(seg);
    }
    into.append(head);
    if (mode === "formatted") {
      var article = document.createElement("div");
      article.className = "md";
      article.append(safeMarkdown(note.text));
      into.append(article);
    } else {
      var pre = document.createElement("pre");
      pre.className = "plain";
      pre.textContent = note.text || "(No agent text is available yet.)";
      into.append(pre);
    }
  }

  function renderPreview(note, body) {
    body.innerHTML = "";
    var preview = note.preview || "extracted";
    if (note.index_status === "indexing" && preview !== "pdf") {
      var wait = document.createElement("p");
      wait.className = "meta";
      wait.textContent = "Indexing this file for search… you can still download the original.";
      body.append(wait);
      return;
    }
    if (preview !== "pdf" && (note.index_status === "failed" || note.index_status === "needs_conversion")) {
      var warn = document.createElement("p");
      warn.className = "status bad";
      warn.textContent = note.index_error || "This file is not indexed.";
      body.append(warn);
    }
    if (preview === "pdf") {
      var host = document.createElement("div");
      body.append(host);
      // Pin the bytes for this visit (viewing copy or original) so range requests stay consistent.
      var url = rawUrl(note.path, false, note.view || "original");
      var started = false;
      function startPdf() {
        if (started) return;
        started = true;
        if (typeof window.homebaseOpenPdf === "function") {
          window.homebaseOpenPdf(host, url, { path: note.path, readOnly: !note.can_change });
        } else {
          fallbackPdf(host, url, note.title);
        }
      }
      if (typeof window.homebaseOpenPdf === "function") startPdf();
      else {
        window.addEventListener("homebase-pdf-ready", startPdf, { once: true });
        setTimeout(startPdf, 10000);
      }
      return;
    }
    if (preview === "image") {
      var img = document.createElement("img");
      img.className = "preview-image";
      img.src = rawUrl(note.path, false);
      img.alt = note.title || note.path;
      body.append(img);
      return;
    }
    if ((preview === "markdown" || preview === "extracted") && md && note.text) {
      body.append(safeMarkdown(note.text));
      return;
    }
    var pre = document.createElement("pre");
    pre.className = "plain";
    pre.textContent = note.text || "(No text could be extracted.)";
    body.append(pre);
  }

  async function openNote(path, refresh) {
    var note = await api("/api/notes/file?path=" + enc(path));
    if (refresh && note.preview === "pdf" && viewingPdf === note.path) {
      // Indexing finished or progressed: update the agent text and status, keep the reader where it is.
      renderAgentText(note, $("agentBody"));
      noteStatus(note);
      if (note.index_status === "indexing") pollNote(path);
      return;
    }
    lastViewedSubject = note.subject || "";
    $("viewTitle").textContent = note.title;
    var metaParts = [note.subject, note.kind, size(note.size), date(note.modified)];
    if (note.shared) metaParts.push("shared by " + note.owner + " · " + accessLabel(note.access));
    $("viewMeta").textContent = metaParts.filter(Boolean).join(", ");
    $("viewMeta").title = note.path;
    var actions = [];
    if (note.can_change && (note.kind === "md" || note.kind === "txt")) {
      actions.push('<a class="button secondary" href="#edit=' + enc(note.path) + '">Edit</a>');
    }
    actions.push('<details class="more"><summary aria-label="More options">⋯</summary><div class="more-menu"><a href="' + rawUrl(note.path, true) + '">Download original</a>' +
      '<button type="button" data-action="agent" aria-pressed="false">View agent text</button>' +
      (note.can_share ? '<button type="button" data-action="share-open" data-path="' + esc(note.path) + '" data-label="Document: ' + esc(note.title) + '">Share…</button>' : "") +
      (note.shared ? '<button type="button" data-action="copy-shared" data-path="' + esc(note.path) + '" data-label="' + esc(note.title) + '">Make a copy</button>' : "") +
      (note.can_delete ? '<button type="button" class="bad" data-action="trash" data-path="' + esc(note.path) + '" data-title="' + esc(note.title) + '">Delete</button>' : "") + "</div></details>");
    $("viewActions").innerHTML = actions.join("");
    show("note");
    document.body.classList.toggle("pdf-open", note.preview === "pdf");
    viewingPdf = note.preview === "pdf" ? note.path : null;
    renderPreview(note, $("viewBody"));
    renderAgentText(note, $("agentBody"));
    $("agentBody").hidden = true;
    $("viewBody").hidden = false;
    // The page's title says it already.
    var own = $("viewBody").querySelector("h1");
    if (own && own === $("viewBody").querySelector("h1, h2, h3, p, ul, table") && own.textContent.trim() === note.title) own.remove();
    renderNoteSides(note);
    noteStatus(note);
    if (note.index_status === "indexing") pollNote(path);
  }

  // Beside a text note: the subject's other files, and the note's headings (layout.css shows them when there is room).
  function renderNoteSides(note) {
    var subject = library.filter(function (s) { return s.name === note.subject && s.library === (note.library || ""); })[0];
    if (!subject) {
      subject = sharedItems.filter(function (s) { return s.kind === "folder" && note.path.indexOf(s.path + "/") === 0; })[0];
    }
    $("noteFiles").innerHTML = subject ? "<h2>" + esc(subject.name) + "</h2><ul>" + subject.notes.map(function (n) {
      return '<li><a href="#view=' + enc(n.path) + '"' + (n.path === note.path ? ' aria-current="page"' : "") + ">" + esc(n.title) + "</a></li>";
    }).join("") + "</ul>" : "";
    renderOutline();
  }

  function renderOutline() {
    var body = $("viewBody").hidden ? $("agentBody") : $("viewBody");
    var nav = $("noteOutline");
    var heads = viewingPdf ? [] : body.querySelectorAll("h1, h2, h3");
    nav.hidden = heads.length < 2;
    nav.innerHTML = "<h2>On this page</h2>";
    Array.prototype.forEach.call(heads, function (h) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "text level-" + h.tagName.charAt(1);
      b.textContent = h.textContent;
      b.addEventListener("click", function () { h.scrollIntoView({ block: "start" }); });
      nav.append(b);
    });
  }

  // ------------------------------------------------------------- sharing, folder delete & make a copy

  var sharePath = null;

  async function refreshShareList() {
    if (!sharePath) return;
    var data = await api("/api/notes/shares?path=" + enc(sharePath));
    var list = $("shareList");
    if (!data.shares.length) {
      list.innerHTML = '<li class="share-empty">Not shared with anyone yet.</li>';
      return;
    }
    list.innerHTML = data.shares.map(function (s) {
      return '<li class="share-row"><span class="share-user">' + esc(s.username) + "</span>" +
        '<select class="share-role" data-share-role="' + esc(s.username) + '" aria-label="Permission for ' + esc(s.username) + '">' +
          '<option value="view"' + (s.access === "view" ? " selected" : "") + '>View only</option>' +
          '<option value="edit"' + (s.access === "edit" ? " selected" : "") + '>Collaborative</option>' +
        "</select>" +
        '<button type="button" class="secondary small bad" data-action="share-remove" data-username="' + esc(s.username) + '">Remove</button></li>';
    }).join("");
  }

  async function openShare(path, label) {
    sharePath = path;
    $("shareWhat").textContent = label || path;
    $("shareList").innerHTML = "";
    status($("shareStatus"), "");
    if (shareTargets === null) {
      try { shareTargets = (await api("/api/notes/share-targets")).users; } catch (err) { shareTargets = []; }
    }
    $("shareUser").innerHTML = shareTargets.length
      ? shareTargets.map(function (u) {
          return '<option value="' + esc(u.username) + '">' + esc(u.username) +
            (u.materials ? "" : " (no Materials access yet)") + "</option>";
        }).join("")
      : '<option value="">No other accounts</option>';
    $("shareAddBtn").disabled = !shareTargets.length;
    $("shareDialog").showModal();
    try {
      await refreshShareList();
    } catch (err) {
      status($("shareStatus"), err.message, "bad");
    }
  }

  $("shareForm").addEventListener("submit", async function (event) {
    event.preventDefault();
    var username = $("shareUser").value;
    var access = $("shareAccess").value;
    if (!username || !sharePath) return;
    try {
      await api("/api/notes/shares", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: sharePath, username: username, access: access }),
      });
      await refreshShareList();
      await loadLibrary();
      status($("shareStatus"), "Shared with " + username + " (" + accessLabel(access) + ").", "good");
    } catch (err) {
      status($("shareStatus"), err.message, "bad");
    }
  });

  $("shareList").addEventListener("change", async function (event) {
    var sel = event.target.closest("[data-share-role]");
    if (!sel || !sharePath) return;
    var username = sel.dataset.shareRole;
    var access = sel.value;
    try {
      await api("/api/notes/shares", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: sharePath, username: username, access: access }),
      });
      await loadLibrary();
      status($("shareStatus"), "Updated " + username + " to " + accessLabel(access) + ".", "good");
    } catch (err) {
      status($("shareStatus"), err.message, "bad");
      refreshShareList().catch(function () {});
    }
  });

  async function removeShare(username) {
    if (!sharePath || !username) return;
    try {
      await api("/api/notes/shares?path=" + enc(sharePath) + "&username=" + enc(username), { method: "DELETE" });
      await refreshShareList();
      await loadLibrary();
      status($("shareStatus"), "Removed " + username + "'s access.", "good");
    } catch (err) {
      status($("shareStatus"), err.message, "bad");
    }
  }

  async function makeCopy(path, label) {
    var targetStatus = !views.note.hidden ? $("viewStatus") : $("libraryStatus");
    try {
      var res = await api("/api/notes/copy", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path: path }),
      });
      await loadLibrary();
      var msg = res.kind === "folder"
        ? 'Copied folder into your library as "' + res.folder + '" (' + res.paths.length + " file" + (res.paths.length === 1 ? "" : "s") + ")."
        : 'Copied "' + (label || fileName(path)) + '" into your folder "' + res.folder + '".';
      status(targetStatus, msg, "good");
    } catch (err) {
      status(targetStatus, err.message, "bad");
    }
  }

  async function deleteFolder(name, count) {
    var n = parseInt(count, 10) || 0;
    var prompt = n > 0
      ? 'Delete folder "' + name + '" and move its ' + n + " file" + (n === 1 ? "" : "s") + " to the trash? Any shares on it will also be removed."
      : 'Delete empty folder "' + name + '"? Any shares on it will also be removed.';
    if (!window.confirm(prompt)) return;
    try {
      await api("/api/notes/subjects?name=" + enc(name), { method: "DELETE" });
      await loadLibrary();
      status($("libraryStatus"), 'Deleted folder "' + name + '".', "good");
    } catch (err) {
      status($("libraryStatus"), err.message, "bad");
    }
  }

  function noteStatus(note) {
    if (note.index_status === "indexing") {
      status($("viewStatus"), note.preview === "pdf" ? "Preparing agent text… the original is readable now." : "Indexing…", "");
    } else if (note.index_status === "failed" || note.index_status === "needs_conversion") {
      status($("viewStatus"), note.index_error || "Not indexed.", "bad");
    } else {
      status($("viewStatus"), "");
    }
  }

  function pollNote(path) {
    setTimeout(function () {
      if (location.hash.indexOf("#view=") === 0 && decodeURIComponent(location.hash.slice(6)) === path) {
        openNote(path, true).catch(function () {});
      }
    }, 2000);
  }

  // The editor's preview, rendered as the finished note will be.
  var previewTimer = null;
  function renderEditPreview() {
    var text = $("editText").value;
    var name = editing || $("editName").value;
    var box = $("editPreview");
    if (md && !/\.txt$/i.test(name)) {
      box.replaceChildren(safeMarkdown(text));
    } else {
      var pre = document.createElement("pre");
      pre.className = "plain";
      pre.textContent = text;
      box.replaceChildren(pre);
    }
  }
  $("editText").addEventListener("input", function () {
    clearTimeout(previewTimer);
    previewTimer = setTimeout(renderEditPreview, 150);
  });

  async function openEdit(path) {
    var note = await api("/api/notes/file?path=" + enc(path));
    editing = note.path;
    lastViewedSubject = note.subject || "";
    $("editTitle").textContent = "Edit " + note.title;
    $("editPath").textContent = note.path;
    $("editNameRow").hidden = true;
    $("editText").value = note.text;
    renderEditPreview();
    status($("editStatus"), "");
    show("edit");
  }

  function openNew(subject) {
    editing = null;
    newSharedFolder = null;
    var target = subject || currentSubject() || "";
    $("editTitle").textContent = "New note";
    $("editPath").textContent = "";
    $("editNameRow").hidden = false;
    $("editSubject").readOnly = false;
    if (target.indexOf("shared:") === 0) {
      newSharedFolder = target.slice(7);
      $("editSubject").value = newSharedFolder.split("/").pop();
      $("editSubject").readOnly = true;
      $("editPath").textContent = "Shared folder: " + newSharedFolder;
    } else {
      $("editSubject").value = target;
    }
    $("editName").value = "";
    $("editText").value = "# \n";
    renderEditPreview();
    status($("editStatus"), "");
    show("edit");
    ($("editSubject").value ? $("editName") : $("editSubject")).focus();
  }

  async function route() {
    var hash = location.hash.replace(/^#/, "");
    try {
      if (hash.indexOf("view=") === 0) return await openNote(decodeURIComponent(hash.slice(5)));
      if (hash.indexOf("edit=") === 0) return await openEdit(decodeURIComponent(hash.slice(5)));
      if (hash.indexOf("new") === 0) return openNew(decodeURIComponent(hash.slice(4)));
      show("library");
      if (lastViewedSubject) fillSubjectSelect();
    } catch (err) {
      show("library");
      status($("uploadStatus"), err.message, "bad");
    }
  }

  // ------------------------------------------------------------- new subject

  async function createSubject() {
    var input = $("newSubjectName");
    var out = $("newSubjectStatus");
    var name = input.value.trim();
    if (!name) return status(out, "Enter a folder name.", "bad");
    if (!SUBJECT_RE.test(name)) return status(out, SUBJECT_ERROR, "bad");
    var existing = subjectNames().filter(function (n) { return n.toLowerCase() === name.toLowerCase(); })[0];
    if (existing) return status(out, 'A subject named "' + existing + '" already exists.', "bad");
    status(out, "Creating…");
    try {
      var res = await api("/api/notes/subjects", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: name }),
      });
      rememberSubject(res.name);
      input.value = "";
      closeNewSubject();
      await loadLibrary();
      status($("uploadStatus"), "Created " + res.name + ". Drop files to add notes, or write a note.", "good");
    } catch (err) {
      status(out, err.message, "bad");
    }
  }

  // ------------------------------------------------------------- upload

  function renderFileList() {
    var files = $("uploadFiles").files;
    var el = $("fileList");
    if (!files.length) {
      el.innerHTML = "";
      el.hidden = true;
      return;
    }
    el.hidden = false;
    el.innerHTML = Array.prototype.map.call(files, function (f) {
      return "<li>" + esc(f.name) + ' <span class="meta">' + size(f.size) + "</span></li>";
    }).join("");
  }

  function setFiles(list) {
    var dt = new DataTransfer();
    var skipped = [];
    for (var i = 0; i < list.length; i++) {
      var suffix = ext(list[i].name);
      if (ACCEPT[suffix]) dt.items.add(list[i]);
      else if (REJECTED[suffix] === "executable") skipped.push(list[i].name + " (executable)");
      else if (REJECTED[suffix] === "archive") skipped.push(list[i].name + " (archive)");
      else skipped.push(list[i].name + " (unsupported type)");
    }
    $("uploadFiles").files = dt.files;
    renderFileList();
    if (skipped.length) {
      status($("uploadStatus"), "Skipped: " + skipped.join(", "), "bad");
    } else if (dt.files.length) {
      status($("uploadStatus"), "");
    }
  }

  function setProgress(loaded, total) {
    var bar = $("uploadProgress");
    var span = bar.firstElementChild;
    if (!total) {
      bar.hidden = true;
      span.style.width = "0%";
      return;
    }
    bar.hidden = false;
    span.style.width = Math.max(4, Math.round((loaded / total) * 100)) + "%";
  }

  function uploadForm(form, onProgress) {
    return new Promise(function (resolve, reject) {
      var xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/notes/upload");
      xhr.withCredentials = true;
      xhr.upload.onprogress = function (event) {
        if (event.lengthComputable && onProgress) onProgress(event.loaded, event.total);
      };
      xhr.onload = function () {
        var body = {};
        try { body = JSON.parse(xhr.responseText); } catch (err) {}
        resolve({ ok: xhr.status >= 200 && xhr.status < 300, status: xhr.status, body: body });
      };
      xhr.onerror = function () { reject(new Error("Network error. Try again.")); };
      xhr.send(form);
    });
  }

  $("uploadForm").addEventListener("submit", async function (event) {
    event.preventDefault();
    var out = $("uploadStatus");
    var subject = currentSubject();
    var files = $("uploadFiles").files;
    if (!subject) return status(out, "Create or choose a subject first.", "bad");
    if (!files.length) return status(out, "Drop or choose at least one file.", "bad");
    var form = new FormData();
    if (subject.indexOf("shared:") === 0) {
      form.append("folder_path", subject.slice(7));
      form.append("subject", subject.slice(7).split("/").pop());
    } else {
      form.append("subject", subject);
    }
    for (var i = 0; i < files.length; i++) form.append("files", files[i], files[i].name);
    $("uploadBtn").disabled = true;
    status(out, "Uploading " + files.length + " file" + (files.length === 1 ? "" : "s") + " to " + subject + "…");
    setProgress(0, 1);
    try {
      var res = await uploadForm(form, setProgress);
      var body = res.body || {};
      var saved = (body.saved || []).length;
      var errors = body.errors || [];
      if (!res.ok && !saved) throw new Error(body.error || errors.join("; ") || "Upload failed (HTTP " + res.status + ")");
      var msg = "Saved " + saved + " file" + (saved === 1 ? "" : "s") + " to " + subject + ".";
      if (errors.length) msg += " Skipped: " + errors.join("; ");
      status(out, msg, errors.length ? "bad" : "good");
      $("uploadFiles").value = "";
      renderFileList();
      rememberSubject(subject);
      await loadLibrary();
    } catch (err) {
      status(out, err.message, "bad");
    } finally {
      setProgress(0, 0);
      $("uploadBtn").disabled = !currentSubject();
    }
  });

  var zone = $("dropZone");
  zone.addEventListener("click", function (event) {
    if (event.target === $("uploadFiles")) return;
    $("uploadFiles").click();
  });
  zone.addEventListener("keydown", function (event) {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      $("uploadFiles").click();
    }
  });
  $("uploadFiles").addEventListener("click", function (event) { event.stopPropagation(); });
  $("uploadFiles").addEventListener("change", function () { setFiles($("uploadFiles").files); });
  zone.addEventListener("dragover", function (event) {
    event.preventDefault();
    zone.classList.add("drag");
  });
  zone.addEventListener("dragleave", function (event) {
    if (!zone.contains(event.relatedTarget)) zone.classList.remove("drag");
  });
  zone.addEventListener("drop", function (event) {
    event.preventDefault();
    zone.classList.remove("drag");
    if (event.dataTransfer && event.dataTransfer.files.length) setFiles(event.dataTransfer.files);
  });
  $("libraryView").addEventListener("dragover", function (event) { event.preventDefault(); });
  $("libraryView").addEventListener("drop", function (event) { event.preventDefault(); });

  $("uploadSubject").addEventListener("change", function () {
    rememberSubject(currentSubject());
    updateUploadTarget();
  });

  $("addToggle").addEventListener("click", function () {  // look.css: only a narrow page folds this box
    this.setAttribute("aria-expanded", String($("addNotes").classList.toggle("is-open")));
  });
  $("newSubjectBtn").addEventListener("click", function () { openNewSubject(false); });
  $("newSubjectCreate").addEventListener("click", function () { createSubject(); });
  $("newSubjectCancel").addEventListener("click", closeNewSubject);
  $("newSubjectName").addEventListener("keydown", function (event) {
    if (event.key === "Enter") {
      event.preventDefault();
      createSubject();
    } else if (event.key === "Escape") {
      event.preventDefault();
      closeNewSubject();
    }
  });

  $("editForm").addEventListener("submit", async function (event) {
    event.preventDefault();
    var out = $("editStatus");
    var path = editing;
    if (!path) {
      var subject = $("editSubject").value.trim();
      var name = $("editName").value.trim();
      if (!subject || !name) return status(out, "Fill in a subject and a file name.", "bad");
      if (!/\.(md|markdown|txt)$/i.test(name)) name += ".md";
      path = newSharedFolder ? (newSharedFolder + "/" + name) : ((myLibrary ? myLibrary + "/" : "") + subject + "/" + name);
      if (exists(path)) return status(out, "A note with that name already exists in " + subject + ".", "bad");
    }
    try {
      await api("/api/notes/file?path=" + enc(path), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: $("editText").value }),
      });
      rememberSubject(fileSubject(path));
      await loadLibrary();
      location.hash = "view=" + enc(path);
    } catch (err) {
      status(out, err.message, "bad");
    }
  });

  $("searchForm").addEventListener("submit", async function (event) {
    event.preventDefault();
    var out = $("searchResults");
    var query = $("searchQuery").value.trim();
    if (!query) { out.innerHTML = ""; return; }
    var params = new URLSearchParams({ q: query });
    if ($("searchSubject").value) params.set("subject", $("searchSubject").value);
    try {
      var hits = (await api("/api/notes/search?" + params)).hits;
      out.innerHTML = hits.length
        ? '<ol class="hits">' + hits.map(function (h) {
            var text = h.text.length > 320 ? h.text.slice(0, 320) + "…" : h.text;
            return '<li><a href="#view=' + enc(h.path) + '">' + esc(h.title) + "</a>" +
              '<span class="meta">' + esc(h.subject) + (h.where ? " › " + esc(h.where) : "") +
              " · score " + h.score + "</span><p>" + esc(text) + "</p></li>";
          }).join("") + "</ol>"
        : '<p class="empty">No matches.</p>';
    } catch (err) {
      out.innerHTML = '<p class="status bad">' + esc(err.message) + "</p>";
    }
  });

  document.addEventListener("click", async function (event) {
    var el = event.target.closest("[data-action]");
    if (!el) return;
    if (el.dataset.action === "new") {
      location.hash = "new=" + enc(currentSubject());
    } else if (el.dataset.action === "agent-mode") {
      try { localStorage.setItem(AGENT_MODE_KEY, el.dataset.mode === "raw" ? "raw" : "formatted"); } catch (err) { /* private mode */ }
      if (agentNote) renderAgentText(agentNote, $("agentBody"));
      renderOutline();
      var again = $("agentBody").querySelector('[data-action="agent-mode"][aria-pressed="true"]');
      if (again) again.focus();
    } else if (el.dataset.action === "agent") {
      var showAgent = $("agentBody").hidden;
      $("agentBody").hidden = !showAgent;
      $("viewBody").hidden = showAgent;
      renderOutline();
      el.setAttribute("aria-pressed", showAgent ? "true" : "false");
      el.textContent = showAgent ? "View original" : "View agent text";
    } else if (el.dataset.action === "share-open") {
      closeMenus();
      openShare(el.dataset.path, el.dataset.label);
    } else if (el.dataset.action === "share-remove") {
      removeShare(el.dataset.username);
    } else if (el.dataset.action === "share-close") {
      $("shareDialog").close();
    } else if (el.dataset.action === "delete-folder") {
      closeMenus();
      deleteFolder(el.dataset.subject, el.dataset.count);
    } else if (el.dataset.action === "copy-shared") {
      closeMenus();
      makeCopy(el.dataset.path, el.dataset.label);
    } else if (el.dataset.action === "new-in-shared") {
      closeMenus();
      location.hash = "new=" + enc("shared:" + el.dataset.path);
    } else if (el.dataset.action === "trash") {
      closeMenus();
      var path = el.dataset.path;
      var label = el.dataset.title || fileName(path);
      if (!window.confirm('Delete "' + label + '" (move it to the trash)? Any shares on it will also be removed.')) return;
      var targetStatus = !views.note.hidden ? $("viewStatus") : $("libraryStatus");
      try {
        await api("/api/notes/file?path=" + enc(path), { method: "DELETE" });
        await loadLibrary();
        if (!views.note.hidden) location.hash = "";
        else status($("libraryStatus"), 'Deleted "' + label + '".', "good");
      } catch (err) {
        status(targetStatus, err.message, "bad");
      }
    }
  });

  // Keep only one three-dots menu open at a time, and close on outside click or Escape.
  document.addEventListener("toggle", function (event) {
    if (event.target && event.target.matches && event.target.matches("details.more") && event.target.open) {
      closeMenus(event.target);
    }
  }, true);
  document.addEventListener("click", function (event) {
    if (!event.target.closest("details.more")) closeMenus();
  });
  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape") closeMenus();
  });

  window.addEventListener("hashchange", route);
  loadLibrary().then(route, function (err) { status($("uploadStatus"), err.message, "bad"); });
})();
