/* Materials PDF viewer: vendored pdf.js with range requests and lazy pages, its own
   scroll area, zoom (buttons, keys, ctrl/cmd+wheel, trackpad and touch pinch), full
   screen, highlights and notes saved to /api/notes/annotations, and the last-read
   spot remembered per material in localStorage.
   Exposes window.homebaseOpenPdf(container, url, {path}) and window.homebaseClosePdf(). */
import * as pdfjsLib from "/static/vendor/pdfjs/pdf.min.mjs";

pdfjsLib.GlobalWorkerOptions.workerSrc = "/static/vendor/pdfjs/pdf.worker.min.mjs";

var COLORS = ["yellow", "green", "blue", "pink"];
var MIN_SCALE = 0.25;
var MAX_SCALE = 8;
var PAD = 12;                       // .pv-pages padding fallback, px
var MAX_CANVAS_PIXELS = 16000000;   // stay under the iOS canvas limit
var KEEP_CANVASES = 14;             // rendered pages kept in memory
var ZOOM_STEP = 1.2;
var MARGIN_W = 280;                 // comment column width, px (matches .pv-margin)
var MARGIN_GAP = 16;                // space between pages and comments
var NARROW = 760;                   // below this viewer width, comments use the list / bottom sheet
var CARD_GAP = 8;
var FIT_MIN_W = 640;                // fit modes shrink a centered page no narrower than this
var COMPOSER_MAX = 220;             // composer textarea grows to this height, then scrolls
var COMMENTS_KEY = "homebase.reader.comments";
var current = null;

var SHORTCUTS = [
  ["Scroll", "wheel, trackpad, arrows, Space, Page Up/Down"],
  ["Zoom", "+ / −, ⌘/Ctrl + wheel, pinch"],
  ["Fit width / fit page", "0 / P"],
  ["Previous / next page", "← / → (when the page fits)"],
  ["Go to page", "G"],
  ["Full screen", "F (Esc exits)"],
  ["Highlight selected text", "select, then a color or H"],
  ["Comment on selected text", "select, then Comment or N"],
  ["Sticky note anywhere", "+ Note (or N), then tap the page"],
  ["Show / hide notes beside the page (list on phones)", "Notes button or C"],
  ["Post a comment", "Enter (Shift+Enter: new line, Esc: cancel)"],
];

function esc(value) {
  return String(value == null ? "" : value).replace(/[&<>"']/g, function (c) {
    return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
  });
}

function bytes(n) {
  if (!n) return "0 KB";
  if (n < 1024 * 1024) return Math.max(1, Math.round(n / 1024)) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}

async function api(method, url, body) {
  var res = await fetch(url, {
    method: method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
    credentials: "same-origin",
  });
  var data = await res.json().catch(function () { return {}; });
  if (!res.ok) throw new Error(data.error || "Request failed (" + res.status + ")");
  return data;
}

window.homebaseClosePdf = function () {
  if (current) current.destroy();
  current = null;
};

window.homebaseOpenPdf = function (container, url, opts) {
  window.homebaseClosePdf();
  current = new Viewer(container, url, opts || {});
  return current;
};

function Viewer(container, url, opts) {
  var path = opts.path || "";
  var readOnly = !!opts.readOnly;
  var posKey = "homebase.reader:" + path;
  var dead = false;
  var pdf = null;
  var task = null;
  var sizes = [];       // page sizes in PDF points, index = page - 1
  var pages = [];       // per-page DOM and render state
  var scale = 1;
  var mode = "width";   // width | page | custom
  var annos = [];
  var near = new Set(); // pages within about a screen of the viewport
  var queue = [];
  var rendering = 0;
  var rendered = [];
  var currentPage = 1;
  var placing = false;
  var pending = null;   // selection captured for the popup
  var editing = null;   // annotation (or draft) in the editor
  var firstShown = false;
  var loaded = 0;
  var total = 0;
  var offs = [];        // listeners to remove on destroy

  container.className = readOnly ? "pv pv-readonly" : "pv";
  container.innerHTML =
    '<div class="pv-bar" role="toolbar" aria-label="Document tools">' +
      '<button type="button" class="pv-btn" data-act="notes" aria-pressed="true" title="Show or hide notes beside the page (C)"><span class="pv-count">Notes</span></button>' +
      '<span class="pv-group pv-pagebox"><input class="pv-page-in" type="text" inputmode="numeric" enterkeyhint="go" aria-label="Page number" title="Go to page (G)" value="1"><span class="pv-page-count">/ …</span></span>' +
      '<span class="pv-group">' +
        '<button type="button" class="pv-btn" data-act="out" title="Zoom out (−)" aria-label="Zoom out">−</button>' +
        '<span class="pv-zoom" aria-live="polite">100%</span>' +
        '<button type="button" class="pv-btn" data-act="in" title="Zoom in (+)" aria-label="Zoom in">+</button>' +
      '</span>' +
      '<span class="pv-group">' +
        '<button type="button" class="pv-btn" data-act="width" aria-pressed="true" title="Fit width (0)">Fit width</button>' +
        '<button type="button" class="pv-btn" data-act="page" aria-pressed="false" title="Fit page (P)">Fit page</button>' +
      '</span>' +
      '<button type="button" class="pv-btn" data-act="place" aria-pressed="false" title="Sticky note: press, then tap the page (N)">+ Note</button>' +
      '<span class="pv-status" role="status"></span>' +
      '<button type="button" class="pv-btn" data-act="help" aria-pressed="false" title="Shortcuts (?)" aria-label="Shortcuts">?</button>' +
      '<button type="button" class="pv-btn" data-act="full" title="Full screen (F)" aria-label="Full screen">' +
        '<svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><path d="M1 5V1h4M9 1h4v4M13 9v4H9M5 13H1V9" fill="none" stroke="currentColor" stroke-width="1.8"/></svg>' +
        ' <span class="pv-full-label">Full screen</span></button>' +
    '</div>' +
    '<div class="pv-progress" hidden><span></span></div>' +
    '<div class="pv-main">' +
      '<div class="pv-scroll" tabindex="0" aria-label="Document pages"><div class="pv-doc"><div class="pv-pages"></div>' +
        '<div class="pv-margin" hidden aria-label="Comments"></div></div></div>' +
      '<aside class="pv-side" hidden aria-label="Highlights and notes">' +
        '<div class="pv-side-head"><strong>Highlights &amp; notes</strong>' +
        '<button type="button" class="pv-btn" data-act="side" aria-label="Close list">×</button></div>' +
        '<ol class="pv-list"></ol>' +
        '<p class="pv-empty">Select text to highlight it or attach a note. Use <b>+ Note</b> to pin a note anywhere on a page.</p>' +
      '</aside>' +
    '</div>' +
    '<div class="pv-help" hidden><strong>Shortcuts</strong><dl>' +
      SHORTCUTS.map(function (s) { return "<dt>" + esc(s[0]) + "</dt><dd>" + esc(s[1]) + "</dd>"; }).join("") +
    '</dl></div>';

  var q = function (sel) { return container.querySelector(sel); };
  var scroller = q(".pv-scroll");
  var pagesEl = q(".pv-pages");
  var side = q(".pv-side");
  var list = q(".pv-list");
  var statusEl = q(".pv-status");
  var progress = q(".pv-progress");
  var pageIn = q(".pv-page-in");
  var helpEl = q(".pv-help");
  var marginEl = q(".pv-margin");
  var commentsOn = true;
  try { commentsOn = localStorage.getItem(COMMENTS_KEY) !== "0"; } catch (err) { /* private mode */ }
  var docEl = q(".pv-doc");
  var active = null;   // annotation id whose card and anchor are selected
  var hot = null;      // annotation id under the pointer

  var pop = document.createElement("div");
  pop.className = "pv-pop";
  pop.hidden = true;
  var editor = document.createElement("form");
  editor.className = "pv-editor";
  editor.hidden = true;
  editor.innerHTML =
    '<p class="pv-quote"></p>' +
    '<textarea rows="2" placeholder="Add a comment…" aria-label="Comment"></textarea>' +
    '<div class="pv-editor-row">' +
      '<button type="submit" class="small pv-submit" disabled>Comment</button>' +
      '<button type="button" class="small secondary" data-ed="cancel">Cancel</button>' +
      '<button type="button" class="small danger" data-ed="delete">Delete</button>' +
    '</div>' +
    '<p class="pv-hint">Enter to post · Shift+Enter for a new line · Esc to cancel</p>';
  var textarea = editor.querySelector("textarea");
  var submitBtn = editor.querySelector(".pv-submit");

  function on(target, type, fn, options) {
    target.addEventListener(type, fn, options);
    offs.push(function () { target.removeEventListener(type, fn, options); });
  }

  var statusTimer = null;
  function setStatus(text, sticky) {
    statusEl.textContent = text || "";
    clearTimeout(statusTimer);
    if (text && !sticky) statusTimer = setTimeout(function () { statusEl.textContent = ""; }, 4000);
  }

  // ------------------------------------------------------------- loading

  progress.hidden = false;
  setStatus("Opening…", true);
  task = pdfjsLib.getDocument({
    url: url,
    // Ask only for the byte ranges a page needs; never pull the whole file up front.
    disableStream: true,
    disableAutoFetch: true,
    rangeChunkSize: 256 * 1024,
    isEvalSupported: false,
  });
  task.onProgress = function (p) {
    if (dead) return;
    loaded = p.loaded || 0;
    total = p.total || total;
    if (!firstShown) {
      progress.firstChild.style.width = total ? Math.min(100, Math.max(4, (100 * loaded) / total)) + "%" : "30%";
      setStatus("Loading first page · " + bytes(loaded) + (total ? " of " + bytes(total) : ""), true);
    }
  };
  task.promise.then(function (doc) {
    if (dead) return;
    pdf = doc;
    q(".pv-page-count").textContent = "/ " + doc.numPages;
    return doc.getPage(1).then(function (first) {
      if (dead) return;
      var vp = first.getViewport({ scale: 1 });
      for (var i = 0; i < doc.numPages; i++) sizes.push({ w: vp.width, h: vp.height });
      buildPages();
      pages[0].proxy = first;
      var saved = loadPos();
      if (saved && saved.mode === "custom" && saved.scale) {
        mode = "custom";
        scale = clamp(saved.scale);
      } else {
        mode = saved && saved.mode === "page" ? "page" : "width";
        scale = fitScale(mode);
      }
      layout();
      if (saved && saved.page > 1 && saved.page <= doc.numPages) {
        scrollToSpot(saved.page, saved.fy || 0);
        setStatus("Back where you left off: page " + saved.page);
      }
      updateZoomUI();
      observe();
      onScroll();
      loadAnnotations();
    });
  }).catch(function (err) {
    if (dead) return;
    progress.hidden = true;
    console.warn("pdf viewer failed", err);
    setStatus("", true);
    var msg = document.createElement("p");
    msg.className = "pv-fail";
    msg.textContent = "This PDF could not be opened in the page viewer. Showing the browser's viewer instead.";
    var frame = document.createElement("iframe");
    frame.className = "pdf-frame";
    frame.src = url;
    frame.title = "PDF";
    pagesEl.replaceChildren(msg, frame);
  });

  function buildPages() {
    var frag = document.createDocumentFragment();
    for (var i = 1; i <= sizes.length; i++) {
      var el = document.createElement("div");
      el.className = "pv-page";
      el.dataset.page = String(i);
      el.innerHTML = '<div class="pv-ph"><span>' + i + '</span></div><div class="pv-hl"></div>' +
        '<div class="textLayer"></div><div class="pv-pins"></div>';
      pages.push({
        num: i, el: el, ph: el.children[0], hl: el.children[1], text: el.children[2], pins: el.children[3],
        canvas: null, proxy: null, at: 0, busy: false, textDone: false, textLayer: null,
      });
      frag.append(el);
    }
    pagesEl.append(frag);
  }

  // ------------------------------------------------------------- layout and zoom

  function clamp(s) { return Math.min(MAX_SCALE, Math.max(MIN_SCALE, s)); }

  function fitScale(m) {
    var s = sizes[currentPage - 1] || sizes[0];
    var pad = parseFloat(getComputedStyle(pagesEl).paddingLeft) || PAD;
    var gutter = marginEl.hidden ? 0 : MARGIN_W + MARGIN_GAP;
    var oneSide = scroller.clientWidth - pad * 2 - gutter;
    var w = Math.max(100, Math.max(oneSide - gutter, Math.min(oneSide, FIT_MIN_W)));
    var h = Math.max(100, scroller.clientHeight - pad * 2);
    return clamp(m === "page" ? Math.min(w / s.w, h / s.h) : w / s.w);
  }

  function sizePage(p) {
    var s = sizes[p.num - 1];
    p.el.style.width = Math.floor(s.w * scale) + "px";
    p.el.style.height = Math.floor(s.h * scale) + "px";
  }

  function layout() {
    pagesEl.style.setProperty("--total-scale-factor", String(scale));
    pages.forEach(sizePage);
    layoutCards();
  }

  function pageAtY(y) {
    var lo = 0, hi = pages.length - 1;
    while (lo < hi) {
      var mid = (lo + hi + 1) >> 1;
      if (pages[mid].el.offsetTop <= y) lo = mid; else hi = mid - 1;
    }
    return pages[lo];
  }

  function anchorAt(cx, cy) {
    var r = scroller.getBoundingClientRect();
    if (cx == null) { cx = r.left + r.width / 2; cy = r.top + r.height / 3; }
    var p = pageAtY(cy - r.top + scroller.scrollTop);
    var pr = p.el.getBoundingClientRect();
    return { p: p, fx: (cx - pr.left) / pr.width, fy: (cy - pr.top) / pr.height, cx: cx, cy: cy };
  }

  function restoreAnchor(a) {
    var pr = a.p.el.getBoundingClientRect();
    scroller.scrollLeft += pr.left + a.fx * pr.width - a.cx;
    scroller.scrollTop += pr.top + a.fy * pr.height - a.cy;
  }

  function setScale(next, nextMode, a) {
    next = clamp(next);
    mode = nextMode;
    if (Math.abs(next - scale) < 0.0005) { updateZoomUI(); return; }
    a = a || anchorAt();
    scale = next;
    layout();
    restoreAnchor(a);
    updateZoomUI();
    rerenderSoon();
    savePosSoon();
  }

  function zoomBy(factor, cx, cy) {
    setScale(scale * factor, "custom", cx == null ? null : anchorAt(cx, cy));
  }

  function fit(m) {
    var a = anchorAt();
    setScale(fitScale(m), m, a);
    if (m === "page") scrollToSpot(currentPage, 0);
  }

  function updateZoomUI() {
    q(".pv-zoom").textContent = Math.round((scale * 72 / 96) * 100) + "%";
    container.querySelectorAll('[data-act="width"]').forEach(function (b) { b.setAttribute("aria-pressed", String(mode === "width")); });
    q('[data-act="page"]').setAttribute("aria-pressed", String(mode === "page"));
  }

  // Batch wheel and pinch updates to one layout per frame.
  var frameZoom = null;
  function zoomFrame(fn) {
    var first = frameZoom === null;
    frameZoom = fn;
    if (first) requestAnimationFrame(function () { var f = frameZoom; frameZoom = null; if (!dead) f(); });
  }

  var wheelFactor = 1;
  var wheelAt = null;
  on(scroller, "wheel", function (e) {
    if (!(e.ctrlKey || e.metaKey)) return;  // plain wheel scrolls the document
    e.preventDefault();
    var dy = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaMode === 2 ? e.deltaY * 400 : e.deltaY;
    dy = Math.max(-60, Math.min(60, dy));
    wheelFactor *= Math.exp(-dy * 0.01);
    wheelAt = [e.clientX, e.clientY];
    zoomFrame(function () {
      var f = wheelFactor;
      wheelFactor = 1;
      zoomBy(f, wheelAt[0], wheelAt[1]);
    });
  }, { passive: false });

  // Touch pinch (phones, tablets). One finger keeps native scrolling.
  var pinch = null;
  function dist(t) { return Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY); }
  function mid(t) { return [(t[0].clientX + t[1].clientX) / 2, (t[0].clientY + t[1].clientY) / 2]; }
  on(scroller, "touchstart", function (e) {
    if (e.touches.length !== 2 || !pages.length) return;
    var m = mid(e.touches);
    pinch = { d: dist(e.touches) || 1, s: scale, a: anchorAt(m[0], m[1]) };
    e.preventDefault();
  }, { passive: false });
  on(scroller, "touchmove", function (e) {
    if (!pinch || e.touches.length !== 2) return;
    e.preventDefault();
    var m = mid(e.touches);
    var next = pinch.s * dist(e.touches) / pinch.d;
    zoomFrame(function () {
      if (!pinch) return;
      setScale(next, "custom", { p: pinch.a.p, fx: pinch.a.fx, fy: pinch.a.fy, cx: m[0], cy: m[1] });
    });
  }, { passive: false });
  on(scroller, "touchend", function (e) { if (e.touches.length < 2) pinch = null; });
  on(scroller, "touchcancel", function () { pinch = null; });

  // Safari trackpad pinch arrives as gesture events.
  var gesture = null;
  on(scroller, "gesturestart", function (e) {
    e.preventDefault();
    if (pinch || !pages.length) return;
    gesture = { s: scale, a: anchorAt(e.clientX, e.clientY) };
  }, { passive: false });
  on(scroller, "gesturechange", function (e) {
    e.preventDefault();
    if (!gesture || pinch) return;
    var g = gesture;
    var next = g.s * e.scale;
    zoomFrame(function () { setScale(next, "custom", { p: g.a.p, fx: g.a.fx, fy: g.a.fy, cx: g.a.cx, cy: g.a.cy }); });
  }, { passive: false });
  on(scroller, "gestureend", function (e) { e.preventDefault(); gesture = null; }, { passive: false });

  // Refit when the viewer changes size (window, chat dock, full screen, side panel).
  var ro = new ResizeObserver(function () {
    if (dead || !pages.length || !scroller.clientWidth) return;
    if (wide() && !side.hidden) setSide(false);
    syncNotesBtn();
    if (updateMargin()) return;
    if (mode === "custom") { centerDoc(); return; }
    var a = anchorAt();
    var next = fitScale(mode);
    if (Math.abs(next - scale) < 0.0005) return;
    scale = next;
    layout();
    restoreAnchor(a);
    updateZoomUI();
    rerenderSoon();
  });
  ro.observe(scroller);

  // ------------------------------------------------------------- rendering

  var io = null;
  function observe() {
    io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        var n = Number(e.target.dataset.page);
        if (e.isIntersecting) { near.add(n); want(pages[n - 1]); } else near.delete(n);
      });
    }, { root: scroller, rootMargin: "100% 50% 100% 50%" });
    pages.forEach(function (p) { io.observe(p.el); });
  }

  var rerenderTimer = null;
  function rerenderSoon() {
    clearTimeout(rerenderTimer);
    rerenderTimer = setTimeout(function () { near.forEach(function (n) { want(pages[n - 1]); }); }, 140);
  }

  function want(p) {
    if (!pdf || dead || !p) return;
    if (p.canvas && p.at === scale) return;
    if (queue.indexOf(p) === -1) queue.push(p);
    pump();
  }

  function pump() {
    while (rendering < 2 && queue.length) {
      queue.sort(function (a, b) { return Math.abs(a.num - currentPage) - Math.abs(b.num - currentPage); });
      var p = queue.shift();
      if (p.busy || !near.has(p.num) || (p.canvas && p.at === scale)) continue;
      rendering++;
      p.busy = true;
      renderPage(p).finally(function (pp) {
        return function () {
          pp.busy = false;
          rendering--;
          if (pp.at !== scale && near.has(pp.num)) want(pp);
          pump();
        };
      }(p));
    }
  }

  function renderPage(p) {
    var target = scale;
    if (!p.canvas) p.ph.classList.add("loading");
    return (p.proxy ? Promise.resolve(p.proxy) : pdf.getPage(p.num)).then(function (page) {
      if (dead) return;
      p.proxy = page;
      var base = page.getViewport({ scale: 1 });
      var s = sizes[p.num - 1];
      if (Math.abs(base.width - s.w) > 0.5 || Math.abs(base.height - s.h) > 0.5) {
        var a = anchorAt();
        sizes[p.num - 1] = { w: base.width, h: base.height };
        sizePage(p);
        layoutCards();
        restoreAnchor(a);
      }
      var vp = page.getViewport({ scale: target });
      var ratio = Math.min(window.devicePixelRatio || 1, Math.sqrt(MAX_CANVAS_PIXELS / (vp.width * vp.height)));
      var canvas = document.createElement("canvas");
      canvas.className = "pv-canvas";
      canvas.width = Math.max(1, Math.floor(vp.width * ratio));
      canvas.height = Math.max(1, Math.floor(vp.height * ratio));
      return page.render({
        canvasContext: canvas.getContext("2d"),
        viewport: vp,
        transform: ratio !== 1 ? [ratio, 0, 0, ratio, 0, 0] : null,
      }).promise.then(function () {
        if (dead) return;
        if (p.canvas) { p.canvas.width = 0; p.canvas.remove(); }
        p.el.insertBefore(canvas, p.hl);
        p.canvas = canvas;
        p.at = target;
        p.ph.hidden = true;
        if (rendered.indexOf(p) === -1) rendered.push(p);
        release();
        if (!firstShown) {
          firstShown = true;
          progress.hidden = true;
          if (statusEl.textContent.indexOf("Loading") === 0) setStatus("", true);
        }
        if (!p.textDone) renderText(p, page);
        else if (p.textLayer) { try { p.textLayer.update({ viewport: vp }); } catch (err) { /* keeps CSS scaling */ } }
      });
    }).catch(function (err) {
      if (dead) return;
      console.warn("page", p.num, err);
      p.ph.classList.remove("loading");
      p.ph.firstChild.textContent = "Page " + p.num + " could not be shown.";
    });
  }

  function renderText(p, page) {
    if (!pdfjsLib.TextLayer) return;
    p.textDone = true;
    var layer = new pdfjsLib.TextLayer({
      textContentSource: page.streamTextContent({ includeMarkedContent: true, disableNormalization: true }),
      container: p.text,
      viewport: page.getViewport({ scale: scale }),
    });
    p.textLayer = layer;
    layer.render().then(function () {
      var end = document.createElement("div");
      end.className = "endOfContent";
      p.text.append(end);
    }).catch(function () {});
  }

  // Drop canvases far from view so long books stay light on memory.
  function release() {
    if (rendered.length <= KEEP_CANVASES) return;
    rendered.sort(function (a, b) { return Math.abs(b.num - currentPage) - Math.abs(a.num - currentPage); });
    while (rendered.length > KEEP_CANVASES) {
      var p = rendered[0];
      if (near.has(p.num)) break;
      rendered.shift();
      if (p.canvas) { p.canvas.width = 0; p.canvas.remove(); p.canvas = null; }
      p.at = 0;
      p.ph.hidden = false;
    }
  }

  // ------------------------------------------------------------- page position

  var scrollFrame = false;
  function onScroll() {
    if (scrollFrame || !pages.length) return;
    scrollFrame = true;
    requestAnimationFrame(function () {
      scrollFrame = false;
      if (dead || !pages.length) return;
      var p = pageAtY(scroller.scrollTop + scroller.clientHeight / 3);
      if (p.num !== currentPage) {
        currentPage = p.num;
        if (document.activeElement !== pageIn) pageIn.value = String(currentPage);
      }
      savePosSoon();
    });
  }
  on(scroller, "scroll", onScroll, { passive: true });

  function scrollToSpot(num, fy) {
    var p = pages[num - 1];
    if (!p) return;
    scroller.scrollTop = Math.max(0, p.el.offsetTop + fy * p.el.offsetHeight - (fy ? scroller.clientHeight / 3 : PAD));
    currentPage = num;
    pageIn.value = String(num);
  }

  function goToPage(num) {
    num = Math.round(Number(num));
    if (!num || !pages.length) { pageIn.value = String(currentPage); return; }
    scrollToSpot(Math.min(pages.length, Math.max(1, num)), 0);
  }

  on(pageIn, "keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); goToPage(pageIn.value); scroller.focus({ preventScroll: true }); }
    if (e.key === "Escape") { pageIn.value = String(currentPage); scroller.focus({ preventScroll: true }); }
  });
  on(pageIn, "focus", function () { pageIn.select(); });
  on(pageIn, "blur", function () { pageIn.value = String(currentPage); });

  var posTimer = null;
  function savePosSoon() {
    clearTimeout(posTimer);
    posTimer = setTimeout(savePos, 400);
  }
  function savePos() {
    if (!pages.length || !path) return;
    var a = anchorAt();
    try {
      localStorage.setItem(posKey, JSON.stringify({
        page: a.p.num, fy: Math.round(a.fy * 1000) / 1000, mode: mode, scale: Math.round(scale * 1000) / 1000,
      }));
    } catch (err) { /* private mode */ }
  }
  function loadPos() {
    try { return JSON.parse(localStorage.getItem(posKey) || "null"); } catch (err) { return null; }
  }
  on(window, "pagehide", savePos);

  // ------------------------------------------------------------- full screen

  function nativeFull() { return document.fullscreenElement === container || document.webkitFullscreenElement === container; }
  function isFull() { return nativeFull() || container.classList.contains("pv-full"); }
  function fullChanged() {
    q(".pv-full-label").textContent = isFull() ? "Exit full screen" : "Full screen";
    scroller.focus({ preventScroll: true });
  }
  function toggleFull() {
    if (container.classList.contains("pv-full")) {
      container.classList.remove("pv-full");
      document.documentElement.classList.remove("pv-locked");
      return fullChanged();
    }
    if (nativeFull()) {
      (document.exitFullscreen || document.webkitExitFullscreen).call(document);
      return;
    }
    var req = container.requestFullscreen || container.webkitRequestFullscreen;
    var pseudo = function () {
      // iPhone Safari has no element full screen: fill the window instead.
      container.classList.add("pv-full");
      document.documentElement.classList.add("pv-locked");
      fullChanged();
    };
    if (!req) return pseudo();
    try {
      var r = req.call(container);
      if (r && r.catch) r.catch(pseudo);
    } catch (err) { pseudo(); }
  }
  on(document, "fullscreenchange", fullChanged);
  on(document, "webkitfullscreenchange", fullChanged);

  // ------------------------------------------------------------- annotations

  function loadAnnotations() {
    if (!path) return;
    api("GET", "/api/notes/annotations?path=" + encodeURIComponent(path)).then(function (data) {
      if (dead) return;
      annos = data.annotations || [];
      if (!updateMargin()) renderCards();
      pages.forEach(function (p) { drawAnnos(p.num); });
      renderList();
    }).catch(function (err) { setStatus("Highlights could not load: " + err.message); });
  }

  function annosOn(num) { return annos.filter(function (a) { return a.page === num; }); }

  function drawAnnos(num) {
    var p = pages[num - 1];
    if (!p) return;
    var hl = "", pins = "";
    annosOn(num).forEach(function (a) {
      var cls = a.id === active ? " pv-active" : "";
      if (a.kind === "highlight") {
        a.rects.forEach(function (r) {
          hl += '<div class="pv-mark pv-' + a.color + cls + '" data-id="' + a.id + '" style="left:' + r[0] * 100 + "%;top:" +
            r[1] * 100 + "%;width:" + r[2] * 100 + "%;height:" + r[3] * 100 + '%"></div>';
        });
        if (a.note && marginEl.hidden) {
          var last = a.rects[a.rects.length - 1];
          pins += '<button type="button" class="pv-pin pv-pin-mini pv-' + a.color + '" data-id="' + a.id + '" title="' +
            esc(a.note.slice(0, 200)) + '" aria-label="Open note" style="left:' + (last[0] + last[2]) * 100 + "%;top:" +
            last[1] * 100 + '%"></button>';
        }
      } else {
        var pt = a.rects[0];
        pins += '<button type="button" class="pv-pin pv-' + a.color + cls + '" data-id="' + a.id + '" title="' +
          esc(a.note.slice(0, 200)) + '" aria-label="Open note" style="left:' + pt[0] * 100 + "%;top:" + pt[1] * 100 + '%"></button>';
      }
    });
    if (editing && editing.draft && editing.parts) {
      // A comment being written on a selection shows where it will land.
      editing.parts.forEach(function (part) {
        if (part.page !== num) return;
        part.rects.forEach(function (r) {
          hl += '<div class="pv-mark pv-pending" style="left:' + r[0] * 100 + "%;top:" + r[1] * 100 + "%;width:" +
            r[2] * 100 + "%;height:" + r[3] * 100 + '%"></div>';
        });
      });
    }
    p.hl.innerHTML = hl;
    p.pins.innerHTML = pins;
  }

  // ------------------------------------------------------------- comment margin

  function wide() { return container.clientWidth >= NARROW; }
  function hasCard(a) { return !!a.note; }

  function marginWanted() {
    return commentsOn && wide() && (annos.some(hasCard) || !!(editing && editing.inMargin));
  }

  // Show or hide the comment column; refit the pages when it changes. Returns true if it changed.
  function updateMargin() {
    var want = marginWanted();
    if (want === !marginEl.hidden) return false;
    var a = pages.length && scroller.clientWidth ? anchorAt() : null;
    marginEl.hidden = !want;
    renderCards();
    pages.forEach(function (p) { drawAnnos(p.num); });
    if (a) {
      if (mode !== "custom") { scale = fitScale(mode); layout(); updateZoomUI(); rerenderSoon(); }
      restoreAnchor(a);
    }
    return true;
  }

  function when(stamp) {
    var d = new Date(stamp);
    if (isNaN(d)) return "";
    var today = new Date();
    if (d.toDateString() === today.toDateString()) return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    return d.toLocaleDateString([], { month: "short", day: "numeric", year: d.getFullYear() === today.getFullYear() ? undefined : "numeric" });
  }

  function anchorY(a) {
    var p = pages[a.page - 1];
    if (!p) return 0;
    return p.el.offsetTop + a.rects[0][1] * p.el.offsetHeight - (a.kind === "note" ? 12 : 4);
  }

  function renderCards() {
    if (marginEl.hidden) { marginEl.replaceChildren(); return; }
    var skip = editing && editing.inMargin ? editing.id : null;
    marginEl.innerHTML = annos.filter(function (a) { return hasCard(a) && a.id !== skip; }).map(function (a) {
      var quote = a.kind === "note" ? "" : a.quote;
      return '<article class="pv-card' + (a.id === active ? " pv-active" : "") + '" data-id="' + a.id + '">' +
        '<header class="pv-card-head"><span class="pv-dot pv-' + a.color + '"></span>' +
        '<span class="pv-card-meta">p. ' + a.page + " · " + esc(when(a.updated_at || a.created_at)) + "</span>" +
        '<button type="button" class="pv-card-more" data-card="menu" aria-label="Comment options" aria-haspopup="true">⋯</button>' +
        '<span class="pv-card-menu" hidden><button type="button" data-card="edit">Edit</button>' +
        '<button type="button" data-card="delete" class="danger">Delete</button></span></header>' +
        (quote ? '<p class="pv-card-quote pv-' + a.color + '">' + esc(quote.length > 140 ? quote.slice(0, 140) + "…" : quote) + "</p>" : "") +
        '<p class="pv-card-note">' + esc(a.note) + "</p></article>";
    }).join("");
    if (editing && editing.inMargin && !editor.hidden) marginEl.append(editor);
    layoutCards();
  }

  // Google Docs-style placement: each card sits level with its anchor; overlapping cards
  // are pushed down, and the active card (or the composer) keeps its spot while the cards
  // above it move up.
  // Keep the pages centered in the viewer and the notes column in the right gutter: a left
  // spacer as wide as the column, shrunk only when the gutter is too narrow at this zoom.
  function centerDoc() {
    var gutter = marginEl.hidden ? 0 : MARGIN_W + MARGIN_GAP;
    var left = gutter ? Math.max(0, Math.min(gutter, scroller.clientWidth - pagesEl.offsetWidth - gutter)) : 0;
    docEl.style.paddingLeft = left ? left + "px" : "";
  }

  function layoutCards() {
    centerDoc();
    if (marginEl.hidden || !pages.length) return;
    var items = [];
    marginEl.querySelectorAll(".pv-card").forEach(function (el) {
      var a = byId(el.dataset.id);
      if (a) items.push({ el: el, y: anchorY(a), key: a.id });
    });
    if (editing && editing.inMargin && !editor.hidden) items.push({ el: editor, y: anchorY(editing), key: "composer" });
    items.sort(function (a, b) { return a.y - b.y; });
    items.forEach(function (it) { it.h = it.el.offsetHeight; });
    var pin = items.findIndex(function (it) { return it.key === "composer"; });
    if (pin < 0) pin = items.findIndex(function (it) { return it.key === active; });
    var tops = [], i;
    if (pin < 0) {
      for (i = 0; i < items.length; i++) tops[i] = Math.max(items[i].y, i ? tops[i - 1] + items[i - 1].h + CARD_GAP : 0);
    } else {
      tops[pin] = Math.max(0, items[pin].y);
      for (i = pin + 1; i < items.length; i++) tops[i] = Math.max(items[i].y, tops[i - 1] + items[i - 1].h + CARD_GAP);
      for (i = pin - 1; i >= 0; i--) tops[i] = Math.min(items[i].y, tops[i + 1] - CARD_GAP - items[i].h);
      for (i = 0; i < items.length; i++) tops[i] = Math.max(tops[i], i ? tops[i - 1] + items[i - 1].h + CARD_GAP : 0);
    }
    items.forEach(function (it, n) { it.el.style.top = Math.round(tops[n]) + "px"; });
    var last = items.length - 1;
    marginEl.style.minHeight = last >= 0 ? Math.round(tops[last] + items[last].h + CARD_GAP) + "px" : "";
  }

  function marked(id) {
    return container.querySelectorAll('.pv-mark[data-id="' + id + '"], .pv-pin[data-id="' + id + '"], .pv-card[data-id="' + id + '"]');
  }

  function setHot(id) {
    if (hot === id) return;
    if (hot != null) marked(hot).forEach(function (el) { el.classList.remove("pv-hot"); });
    hot = id;
    if (id != null) marked(id).forEach(function (el) { el.classList.add("pv-hot"); });
  }

  function setActive(id) {
    if (active === id) return;
    if (active != null) marked(active).forEach(function (el) { el.classList.remove("pv-active"); });
    active = id;
    if (id != null) marked(id).forEach(function (el) { el.classList.add("pv-active"); });
    layoutCards();
  }

  function setComments(onOff) {
    commentsOn = onOff;
    try { localStorage.setItem(COMMENTS_KEY, onOff ? "1" : "0"); } catch (err) { /* private mode */ }
    if (!onOff && editing && editing.inMargin) closeEditor();
    if (!updateMargin()) renderCards();
    syncNotesBtn();
    setStatus(onOff ? "" : "Notes hidden (C shows them)");
  }

  // One Notes button: beside-the-page column on wide screens, the list panel on phones.
  function toggleNotes() {
    if (wide()) setComments(!commentsOn);
    else setSide(side.hidden);
  }

  function syncNotesBtn() {
    q('[data-act="notes"]').setAttribute("aria-pressed", String(wide() ? commentsOn : !side.hidden));
  }

  on(marginEl, "mouseover", function (e) {
    var card = e.target.closest(".pv-card");
    setHot(card ? Number(card.dataset.id) : null);
  });
  on(marginEl, "mouseleave", function () { setHot(null); });
  on(marginEl, "click", function (e) {
    var card = e.target.closest(".pv-card");
    if (!card) return;
    var a = byId(card.dataset.id);
    if (!a) return;
    var t = e.target.closest("[data-card]");
    var menu = card.querySelector(".pv-card-menu");
    if (t && t.dataset.card === "menu") {
      var open = menu.hidden;
      marginEl.querySelectorAll(".pv-card-menu").forEach(function (m) { m.hidden = true; });
      menu.hidden = !open;
      return;
    }
    menu.hidden = true;
    if (t && t.dataset.card === "edit") return openEditor(a);
    if (t && t.dataset.card === "delete") return deleteAnno(a);
    hidePop();
    setActive(a.id);
    flash(a);
  });

  function flash(a) {
    var p = pages[a.page - 1];
    if (!p) return;
    p.el.querySelectorAll('[data-id="' + a.id + '"]').forEach(function (el) {
      el.classList.remove("pv-flash");
      void el.offsetWidth;
      el.classList.add("pv-flash");
    });
  }

  // Hovering a commented highlight or note pin lights up its card.
  var hoverFrame = false, hoverEvt = null;
  on(scroller, "pointermove", function (e) {
    if (pointerDown || marginEl.hidden || e.pointerType === "touch") return;
    hoverEvt = e;
    if (hoverFrame) return;
    hoverFrame = true;
    requestAnimationFrame(function () {
      hoverFrame = false;
      var ev = hoverEvt;
      if (dead || !ev || ev.target.closest(".pv-margin")) return;
      var pin = ev.target.closest(".pv-pin");
      if (pin) return setHot(Number(pin.dataset.id));
      var pageEl = ev.target.closest(".pv-page");
      if (!pageEl) return setHot(null);
      var hit = hitHighlight(pageEl, ev.clientX, ev.clientY, true);
      setHot(hit ? hit.id : null);
    });
  });

  function hitHighlight(pageEl, cx, cy, notedOnly) {
    var pr = pageEl.getBoundingClientRect();
    var x = (cx - pr.left) / pr.width, y = (cy - pr.top) / pr.height;
    return annosOn(Number(pageEl.dataset.page)).filter(function (a) {
      return a.kind === "highlight" && (!notedOnly || a.note) && a.rects.some(function (r) {
        return x >= r[0] && x <= r[0] + r[2] && y >= r[1] - 0.004 && y <= r[1] + r[3] + 0.004;
      });
    }).pop();
  }

  function byId(id) { return annos.filter(function (a) { return a.id === Number(id); })[0]; }

  function upsert(a) {
    var i = annos.findIndex(function (x) { return x.id === a.id; });
    if (i === -1) annos.push(a); else annos[i] = a;
    if (!updateMargin()) { renderCards(); drawAnnos(a.page); }
    renderList();
  }

  function removeAnno(a) {
    annos = annos.filter(function (x) { return x.id !== a.id; });
    if (active === a.id) active = null;
    if (hot === a.id) hot = null;
    if (!updateMargin()) { renderCards(); drawAnnos(a.page); }
    renderList();
  }

  function renderList() {
    var sorted = annos.slice().sort(function (a, b) { return a.page - b.page || a.rects[0][1] - b.rects[0][1] || a.id - b.id; });
    var noted = annos.filter(hasCard).length;
    q(".pv-count").textContent = noted ? "Notes (" + noted + ")" : "Notes";
    syncNotesBtn();
    q(".pv-empty").hidden = sorted.length > 0;
    list.innerHTML = sorted.map(function (a) {
      var head = a.kind === "note" ? "Sticky note" : a.quote ? "“" + a.quote.slice(0, 180) + (a.quote.length > 180 ? "…" : "") + "”" : "Highlight";
      return '<li data-id="' + a.id + '"><button type="button" class="pv-item" data-go="' + a.id + '">' +
        '<span class="pv-dot pv-' + a.color + '"></span><span class="pv-item-page">p. ' + a.page + "</span>" +
        '<span class="pv-item-quote">' + esc(head) + "</span>" +
        (a.note ? '<span class="pv-item-note">' + esc(a.note) + "</span>" : "") +
        '</button><span class="pv-item-acts"><button type="button" class="text" data-edit="' + a.id + '">' +
        (a.note ? "Edit note" : "Add note") + '</button><button type="button" class="text" data-del="' + a.id + '">Delete</button></span></li>';
    }).join("");
  }

  function jumpTo(a, then) {
    scrollToSpot(a.page, a.rects[0][1] || 0.001);
    if (a.note) setActive(a.id);
    flash(a);
    if (then) then();
  }

  function setSide(open) {
    side.hidden = !open;
    syncNotesBtn();
  }

  on(list, "click", function (e) {
    var t = e.target.closest("button");
    if (!t) return;
    var a = byId(t.dataset.go || t.dataset.edit || t.dataset.del);
    if (!a) return;
    if (t.dataset.go) {
      jumpTo(a);
      if (container.clientWidth < 700) setSide(false);
    } else if (t.dataset.edit) {
      if (container.clientWidth < 700) setSide(false);
      jumpTo(a, function () { openEditor(a); });
    } else if (t.dataset.del) {
      deleteAnno(a);
    }
  });

  function deleteAnno(a) {
    if (readOnly) return;
    api("DELETE", "/api/notes/annotations/" + a.id).then(function () {
      if (editing && editing.id === a.id) closeEditor();
      removeAnno(a);
      hidePop();
      setStatus(a.kind === "note" ? "Note deleted" : "Highlight deleted");
    }).catch(function (err) { setStatus(err.message); });
  }

  // Selection → popup with colors and Note.
  function normRects(p, rectList) {
    var pr = p.el.getBoundingClientRect();
    var out = [];
    for (var i = 0; i < rectList.length; i++) {
      var r = rectList[i];
      var l = Math.max(r.left, pr.left), t = Math.max(r.top, pr.top);
      var rr = Math.min(r.right, pr.right), b = Math.min(r.bottom, pr.bottom);
      if (rr - l < 1 || b - t < 1 || b - t > pr.height * 0.08) continue;
      out.push([(l - pr.left) / pr.width, (t - pr.top) / pr.height, (rr - l) / pr.width, (b - t) / pr.height]);
    }
    out.sort(function (a, b) { return a[1] - b[1] || a[0] - b[0]; });
    var merged = [];
    out.forEach(function (r) {
      var m = merged[merged.length - 1];
      if (m && Math.abs(m[1] - r[1]) < m[3] * 0.5 && Math.abs(m[3] - r[3]) < m[3] * 0.6 && r[0] <= m[0] + m[2] + 0.015) {
        var right = Math.max(m[0] + m[2], r[0] + r[2]), bottom = Math.max(m[1] + m[3], r[1] + r[3]);
        m[0] = Math.min(m[0], r[0]); m[1] = Math.min(m[1], r[1]);
        m[2] = right - m[0]; m[3] = bottom - m[1];
      } else merged.push(r.slice());
    });
    return merged.slice(0, 200);
  }

  function selection() {
    var sel = window.getSelection();
    if (!sel || sel.isCollapsed || !sel.rangeCount) return null;
    var range = sel.getRangeAt(0);
    if (!pagesEl.contains(range.commonAncestorContainer)) return null;
    var parts = [];
    pages.forEach(function (p) {
      if (!p.textDone || !range.intersectsNode(p.text)) return;
      var r = document.createRange();
      r.selectNodeContents(p.text);
      if (p.text.contains(range.startContainer)) r.setStart(range.startContainer, range.startOffset);
      if (p.text.contains(range.endContainer)) r.setEnd(range.endContainer, range.endOffset);
      var quote = r.toString().replace(/\s+/g, " ").trim();
      var rects = normRects(p, r.getClientRects());
      if (quote && rects.length) parts.push({ page: p.num, rects: rects, quote: quote });
    });
    return parts.length ? parts : null;
  }

  function swatches(active) {
    return COLORS.map(function (c) {
      return '<button type="button" class="pv-swatch pv-' + c + (c === active ? " on" : "") + '" data-color="' + c +
        '" title="Highlight ' + c + '" aria-label="Highlight ' + c + '"></button>';
    }).join("");
  }

  function placeIn(el, num, x, y) {
    // Position a floating element in page coordinates so it scrolls with the text.
    var p = pages[num - 1];
    container.querySelectorAll(".pv-front").forEach(function (f) { if (f !== p.el) f.classList.remove("pv-front"); });
    p.el.classList.add("pv-front");
    p.el.append(el);
    el.hidden = false;
    var w = p.el.clientWidth, h = p.el.clientHeight;
    var left = Math.min(Math.max(4, x * w - el.offsetWidth / 2), Math.max(4, w - el.offsetWidth - 4));
    el.style.left = left + "px";
    el.style.top = Math.min(y * h + 8, h + 4) + "px";
  }

  function showSelectionPop() {
    var parts = selection();
    if (!parts) {
      if (pop.dataset.mode === "select") hidePop();
      return;
    }
    pending = parts;
    var last = parts[parts.length - 1];
    var r = last.rects[last.rects.length - 1];
    pop.dataset.mode = "select";
    pop.innerHTML = swatches(null) + '<button type="button" class="pv-pop-btn" data-pop="note">Comment</button>';
    placeIn(pop, last.page, r[0] + r[2], r[1] + r[3]);
  }

  function showHighlightPop(a) {
    pending = null;
    pop.dataset.mode = "anno";
    pop.dataset.id = String(a.id);
    pop.innerHTML = swatches(a.color) +
      '<button type="button" class="pv-pop-btn" data-pop="edit">' + (a.note ? "Edit comment" : "Comment") + "</button>" +
      '<button type="button" class="pv-pop-btn danger" data-pop="delete" aria-label="Delete highlight">Delete</button>';
    var r = a.rects[a.rects.length - 1];
    placeIn(pop, a.page, r[0] + r[2] / 2, r[1] + r[3]);
  }

  function hidePop() {
    pop.hidden = true;
    pop.dataset.mode = "";
    pending = null;
  }

  function highlightSelection(color, withNote) {
    var parts = pending || selection();
    if (!parts) return false;
    hidePop();
    var sel = window.getSelection();
    if (sel) sel.removeAllRanges();
    if (withNote) {
      // Nothing is saved until the comment is posted; Cancel leaves no highlight behind.
      openEditor({
        draft: true, kind: "highlight", color: color, page: parts[0].page, rects: parts[0].rects, parts: parts,
        quote: parts.map(function (part) { return part.quote; }).join(" "), note: "",
      });
      return true;
    }
    Promise.all(parts.map(function (part) {
      return api("POST", "/api/notes/annotations", {
        path: path, page: part.page, kind: "highlight", color: color, rects: part.rects, quote: part.quote,
      });
    })).then(function (results) {
      results.forEach(function (r) { upsert(r.annotation); });
      if (withNote && results[0]) openEditor(results[0].annotation);
    }).catch(function (err) { setStatus("Could not save: " + err.message); });
    return true;
  }

  on(pop, "mousedown", function (e) { e.preventDefault(); });  // keep the text selection alive
  on(pop, "click", function (e) {
    var t = e.target.closest("button");
    if (!t) return;
    if (pop.dataset.mode === "select") {
      if (t.dataset.color) highlightSelection(t.dataset.color, false);
      else if (t.dataset.pop === "note") highlightSelection("yellow", true);
      return;
    }
    var a = byId(pop.dataset.id);
    if (!a) return hidePop();
    if (t.dataset.color) {
      api("PATCH", "/api/notes/annotations/" + a.id, { color: t.dataset.color }).then(function (r) {
        upsert(r.annotation);
        showHighlightPop(r.annotation);
      }).catch(function (err) { setStatus(err.message); });
    } else if (t.dataset.pop === "edit") {
      hidePop();
      openEditor(a);
    } else if (t.dataset.pop === "delete") {
      deleteAnno(a);
    }
  });

  var selTimer = null;
  on(document, "selectionchange", function () {
    clearTimeout(selTimer);
    selTimer = setTimeout(function () { if (!dead && !pointerDown && !readOnly) showSelectionPop(); }, 250);
  });

  // Clicks on the page: open a highlight, drop a sticky note, or dismiss popups.
  var pointerDown = null;
  on(scroller, "pointerdown", function (e) {
    pointerDown = { x: e.clientX, y: e.clientY };
    var tl = e.target.closest(".textLayer");
    if (tl) tl.classList.add("selecting");
  });
  on(document, "pointerup", function (e) {
    container.querySelectorAll(".textLayer.selecting").forEach(function (t) { t.classList.remove("selecting"); });
    var down = pointerDown;
    pointerDown = null;
    if (!down || dead) return;
    var moved = Math.hypot(e.clientX - down.x, e.clientY - down.y) > 5;
    if (moved) { setTimeout(showSelectionPop, 0); return; }
    if (e.target.closest(".pv-pop, .pv-editor, .pv-margin")) return;
    var pin = e.target.closest(".pv-pin");
    if (pin) {
      var pa = byId(pin.dataset.id);
      if (!pa) return;
      hidePop();
      if (!marginEl.hidden) { setActive(pa.id); flash(pa); } else openEditor(pa);
      return;
    }
    var pageEl = e.target.closest(".pv-page");
    if (!pageEl || !scroller.contains(pageEl)) return;
    var num = Number(pageEl.dataset.page);
    var pr = pageEl.getBoundingClientRect();
    var x = (e.clientX - pr.left) / pr.width, y = (e.clientY - pr.top) / pr.height;
    if (placing) {
      setPlacing(false);
      openEditor({ draft: true, kind: "note", page: num, rects: [[x, y, 0, 0]], color: "yellow", note: "", quote: "" });
      return;
    }
    var sel = window.getSelection();
    if (sel && !sel.isCollapsed) return;
    var hit = hitHighlight(pageEl, e.clientX, e.clientY, false);
    if (hit) {
      if (editing && !editing.draft) closeEditor();
      setActive(hit.note ? hit.id : null);
      showHighlightPop(hit);
    } else {
      hidePop();
      setActive(null);
    }
  });

  function setPlacing(onOff) {
    placing = onOff;
    container.classList.toggle("pv-placing", onOff);
    q('[data-act="place"]').setAttribute("aria-pressed", String(onOff));
    setStatus(onOff ? "Tap the page where the note should go (Esc cancels)" : "", onOff);
  }

  // Comment composer: a card in the margin beside its anchor on wide screens, otherwise a
  // small popup on the page (a bottom sheet on phones). The textarea starts at two lines
  // and grows with the text up to COMPOSER_MAX, then scrolls.
  function openEditor(a) {
    if (readOnly) return;
    if (editing) closeEditor(true);
    editing = Object.assign({}, a, { inMargin: commentsOn && wide() });
    hidePop();
    var quote = editor.querySelector(".pv-quote");
    quote.textContent = a.kind === "highlight" && a.quote
      ? "“" + a.quote.slice(0, 140) + (a.quote.length > 140 ? "…" : "") + "”"
      : (a.draft ? "New note on page " : "Note on page ") + a.page;
    textarea.value = a.note || "";
    submitBtn.textContent = a.note ? "Save" : "Comment";
    editor.querySelector('[data-ed="delete"]').hidden = !!a.draft || editing.inMargin;
    editor.classList.toggle("pv-in-margin", editing.inMargin);
    if (editing.inMargin) {
      editor.style.left = "";
      editor.hidden = false;
      if (!a.draft) setActive(a.id);
      if (!updateMargin()) renderCards();
    } else {
      var r = a.rects[a.rects.length - 1];
      placeIn(editor, a.page, r[0] + r[2] / 2, r[1] + r[3]);
    }
    if (a.draft && a.parts) a.parts.forEach(function (part) { drawAnnos(part.page); });
    grow();
    textarea.focus({ preventScroll: true });
  }

  function grow() {
    textarea.style.height = "auto";
    var full = textarea.scrollHeight + 2;  // + top and bottom border
    textarea.style.height = Math.min(full, COMPOSER_MAX) + "px";
    textarea.style.overflowY = full > COMPOSER_MAX ? "auto" : "hidden";
    submitBtn.disabled = !textarea.value.trim();
    if (editing && editing.inMargin) layoutCards();
  }

  function closeEditor(keepMargin) {
    var was = editing;
    editor.hidden = true;
    editing = null;
    if (!was) return;
    if (was.draft && was.parts) was.parts.forEach(function (part) { drawAnnos(part.page); });
    if (was.inMargin) {
      container.append(editor);  // park it hidden outside the margin
      if (keepMargin || !updateMargin()) renderCards();
    }
  }

  function saveEditor() {
    var a = editing;
    if (!a) return;
    var text = textarea.value.trim();
    var req;
    if (a.draft && a.parts) {
      req = Promise.all(a.parts.map(function (part, i) {
        return api("POST", "/api/notes/annotations", {
          path: path, page: part.page, kind: "highlight", color: a.color, rects: part.rects, quote: part.quote,
          note: i === 0 ? text : "",
        });
      }));
    } else if (a.draft) {
      if (!text) return closeEditor();
      req = api("POST", "/api/notes/annotations", { path: path, page: a.page, kind: "note", rects: a.rects, color: a.color, note: text });
    } else if (a.kind === "note" && !text) {
      return deleteAnno(a);
    } else {
      req = api("PATCH", "/api/notes/annotations/" + a.id, { note: text });
    }
    submitBtn.disabled = true;
    req.then(function (r) {
      var saved = (Array.isArray(r) ? r : [r]).map(function (x) { return x.annotation; });
      closeEditor(true);
      saved.forEach(upsert);
      if (saved[0] && saved[0].note) setActive(saved[0].id);
      setStatus("Saved");
      scroller.focus({ preventScroll: true });
    }).catch(function (err) {
      submitBtn.disabled = false;
      setStatus("Could not save: " + err.message);
    });
  }

  on(editor, "submit", function (e) { e.preventDefault(); if (textarea.value.trim()) saveEditor(); });
  on(editor, "click", function (e) {
    var t = e.target.closest("button");
    if (!t) return;
    if (t.dataset.ed === "cancel") { closeEditor(); scroller.focus({ preventScroll: true }); }
    if (t.dataset.ed === "delete" && editing && !editing.draft) deleteAnno(editing);
  });
  on(textarea, "input", grow);
  on(textarea, "keydown", function (e) {
    // Enter (or Cmd/Ctrl+Enter) posts; Shift+Enter is a new line; never while an IME is composing.
    if (e.key === "Enter" && !e.shiftKey && !e.altKey && !e.isComposing && e.keyCode !== 229) {
      e.preventDefault();
      if (textarea.value.trim()) saveEditor();
      return;
    }
    if (e.key === "Escape" && !e.isComposing) {
      e.preventDefault();
      e.stopPropagation();
      closeEditor();
      scroller.focus({ preventScroll: true });
    }
  });

  // ------------------------------------------------------------- toolbar and keys

  on(q(".pv-bar"), "click", function (e) {
    var t = e.target.closest("[data-act]");
    if (!t) return;
    var act = t.dataset.act;
    if (act === "in") zoomBy(ZOOM_STEP);
    else if (act === "out") zoomBy(1 / ZOOM_STEP);
    else if (act === "width" || act === "page") fit(act);
    else if (act === "full") toggleFull();
    else if (act === "notes") toggleNotes();
    else if (act === "place") setPlacing(!placing);
    else if (act === "help") { helpEl.hidden = !helpEl.hidden; t.setAttribute("aria-pressed", String(!helpEl.hidden)); }
  });
  on(side, "click", function (e) { if (e.target.closest('.pv-side-head [data-act="side"]')) setSide(false); });

  function visible() { return container.isConnected && container.getClientRects().length > 0; }

  on(document, "keydown", function (e) {
    if (dead || !visible() || !pages.length) return;
    var t = e.target;
    var typing = t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName));
    if (e.key === "Escape") {
      if (!editor.hidden) { closeEditor(); return; }
      if (!pop.hidden) { hidePop(); return; }
      if (placing) { setPlacing(false); return; }
      if (!helpEl.hidden) { helpEl.hidden = true; return; }
      if (container.classList.contains("pv-full")) { toggleFull(); return; }
      return;
    }
    if (typing || e.altKey) return;
    var mod = e.ctrlKey || e.metaKey;
    var k = e.key;
    var done = true;
    if (mod) {
      // Zoom the document, not the whole page, while it is open.
      if (k === "=" || k === "+") zoomBy(ZOOM_STEP);
      else if (k === "-" || k === "_") zoomBy(1 / ZOOM_STEP);
      else if (k === "0") fit("width");
      else done = false;
    } else if (k === "+" || k === "=") zoomBy(ZOOM_STEP);
    else if (k === "-" || k === "_") zoomBy(1 / ZOOM_STEP);
    else if (k === "0") fit("width");
    else if (k === "p" || k === "P") fit("page");
    else if (k === "f" || k === "F") toggleFull();
    else if (k === "c" || k === "C" || k === "l" || k === "L") toggleNotes();
    else if (k === "g" || k === "G") pageIn.focus();
    else if (k === "?") helpEl.hidden = !helpEl.hidden;
    else if (k === "h" || k === "H") done = highlightSelection("yellow", false);
    else if (k === "n" || k === "N") { if (!highlightSelection("yellow", true)) setPlacing(!placing); }
    else if ((k === "ArrowLeft" || k === "ArrowRight") && scroller.scrollWidth <= scroller.clientWidth + 1) {
      goToPage(currentPage + (k === "ArrowRight" ? 1 : -1));
    } else if (!container.contains(t) && /^(ArrowDown|ArrowUp|PageDown|PageUp|Home|End| )$/.test(k)) {
      // Focus is outside the viewer (e.g. on the page body): still scroll the document.
      var hgt = scroller.clientHeight;
      var by = { ArrowDown: 60, ArrowUp: -60, PageDown: hgt * 0.9, PageUp: -hgt * 0.9, " ": e.shiftKey ? -hgt * 0.9 : hgt * 0.9 }[k];
      if (k === "Home") scroller.scrollTop = 0;
      else if (k === "End") scroller.scrollTop = scroller.scrollHeight;
      else scroller.scrollBy(0, by);
      scroller.focus({ preventScroll: true });
    } else done = false;
    if (done) e.preventDefault();
  });

  scroller.focus({ preventScroll: true });

  // ------------------------------------------------------------- teardown

  this.destroy = function () {
    if (dead) return;
    savePos();
    dead = true;
    offs.forEach(function (off) { off(); });
    if (io) io.disconnect();
    ro.disconnect();
    clearTimeout(rerenderTimer);
    clearTimeout(posTimer);
    clearTimeout(selTimer);
    clearTimeout(statusTimer);
    if (container.classList.contains("pv-full")) document.documentElement.classList.remove("pv-locked");
    if (nativeFull()) (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    if (task) task.destroy();
    container.innerHTML = "";
    container.className = "";
  };
}

window.dispatchEvent(new Event("homebase-pdf-ready"));
