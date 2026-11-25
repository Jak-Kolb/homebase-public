// @mention autocomplete for the board composer and reply boxes (/board).
// Typing @ plus word characters at the caret shows the handles that ping someone
// (GET /api/board/mentionables): arrows move, Enter/Tab insert "@handle ", Esc closes.
(function () {
  "use strict";
  var people = [];
  var menu = null, items = [], sel = 0, target = null, start = -1;
  var TRIGGER = /(^|[^\w@])@([\w-]{0,40})$/;

  fetch("/api/board/mentionables", { credentials: "same-origin" })
    .then(function (r) { return r.ok ? r.json() : []; })
    .then(function (list) { people = Array.isArray(list) ? list : []; })
    .catch(function () { people = []; });

  function isBox(el) {
    return el && el.tagName === "TEXTAREA" && (el.id === "composeBody" || el.closest(".reply-form"));
  }

  function close() {
    if (menu) menu.hidden = true;
    items = []; target = null; start = -1;
  }

  function ensureMenu() {
    if (menu) return menu;
    menu = document.createElement("ul");
    menu.className = "mention-menu";
    menu.setAttribute("role", "listbox");
    menu.hidden = true;
    // mousedown (not click) so the textarea keeps focus.
    menu.addEventListener("mousedown", function (ev) {
      var li = ev.target.closest("li[data-i]");
      if (!li) return;
      ev.preventDefault();
      pick(Number(li.dataset.i));
    });
    document.body.appendChild(menu);
    return menu;
  }

  // Pixel position of the caret inside a textarea, via an off-screen mirror.
  function caretXY(ta, pos) {
    var cs = getComputedStyle(ta), div = document.createElement("div");
    ["fontFamily", "fontSize", "fontWeight", "lineHeight", "letterSpacing", "paddingTop", "paddingLeft",
     "paddingRight", "borderTopWidth", "borderLeftWidth", "boxSizing", "width", "tabSize"].forEach(function (k) { div.style[k] = cs[k]; });
    div.style.position = "absolute"; div.style.visibility = "hidden";
    div.style.whiteSpace = "pre-wrap"; div.style.wordWrap = "break-word"; div.style.top = "0"; div.style.left = "-9999px";
    div.textContent = ta.value.slice(0, pos);
    var span = document.createElement("span");
    span.textContent = "\u200b";
    div.appendChild(span);
    document.body.appendChild(div);
    var x = span.offsetLeft, y = span.offsetTop + span.offsetHeight;
    document.body.removeChild(div);
    return { x: x, y: y - ta.scrollTop };
  }

  function esc(s) {
    return String(s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; });
  }

  function update(ta) {
    if (!people.length || ta.selectionStart !== ta.selectionEnd) return close();
    var before = ta.value.slice(0, ta.selectionStart);
    var m = TRIGGER.exec(before);
    if (!m) return close();
    var q = m[2].toLowerCase();
    var pre = [], sub = [];
    people.forEach(function (p) {
      var h = p.handle.toLowerCase(), l = String(p.label || "").toLowerCase();
      if (h.indexOf(q) === 0 || l.indexOf(q) === 0) pre.push(p);
      else if (q && (h.indexOf(q) > 0 || l.indexOf(q) > 0)) sub.push(p);
    });
    items = pre.concat(sub);
    if (!items.length) return close();
    target = ta; start = ta.selectionStart - m[2].length - 1; sel = 0;
    ensureMenu();
    render();
    var r = ta.getBoundingClientRect(), c = caretXY(ta, ta.selectionStart);
    var top = r.top + Math.min(Math.max(c.y, 0), r.height) + 4;
    var left = Math.min(r.left + c.x, r.right - 240);
    menu.style.left = Math.max(8, left) + window.scrollX + "px";
    menu.style.top = top + window.scrollY + "px";
    menu.hidden = false;
  }

  function render() {
    menu.innerHTML = items.map(function (p, i) {
      return '<li role="option" data-i="' + i + '"' + (i === sel ? ' class="active" aria-selected="true"' : "") + '>' +
        '<span class="mention-handle">@' + esc(p.handle) + '</span> <span class="mention-label">' + esc(p.label || "") + "</span></li>";
    }).join("");
    var a = menu.querySelector("li.active");
    if (a && a.scrollIntoView) a.scrollIntoView({ block: "nearest" });
  }

  function pick(i) {
    var p = items[i], ta = target;
    if (!p || !ta) return close();
    var end = ta.selectionStart, insert = "@" + p.handle + " ";
    ta.value = ta.value.slice(0, start) + insert + ta.value.slice(end);
    var caret = start + insert.length;
    ta.setSelectionRange(caret, caret);
    ta.dispatchEvent(new Event("input", { bubbles: true }));
    close();
    ta.focus();
  }

  document.addEventListener("input", function (ev) { if (isBox(ev.target)) update(ev.target); });
  document.addEventListener("click", function (ev) {
    if (isBox(ev.target)) update(ev.target);
    else if (!(menu && menu.contains(ev.target))) close();
  });
  document.addEventListener("focusout", function (ev) { if (ev.target === target) setTimeout(function () { if (document.activeElement !== target) close(); }, 0); });
  window.addEventListener("resize", close);
  window.addEventListener("scroll", function () { if (target) update(target); }, true);
  // Capture phase, so Enter/Tab pick a handle instead of adding a newline or moving focus.
  document.addEventListener("keydown", function (ev) {
    if (!menu || menu.hidden || ev.target !== target) return;
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      sel = (sel + (ev.key === "ArrowDown" ? 1 : items.length - 1)) % items.length;
      render();
    } else if ((ev.key === "Enter" || ev.key === "Tab") && !ev.shiftKey && !ev.ctrlKey && !ev.metaKey && !ev.altKey) {
      pick(sel);
    } else if (ev.key === "Escape") {
      close();
    } else {
      return;
    }
    ev.preventDefault();
    ev.stopPropagation();
  }, true);
  document.addEventListener("keyup", function (ev) {
    if (isBox(ev.target) && (ev.key === "ArrowLeft" || ev.key === "ArrowRight" || ev.key === "Home" || ev.key === "End")) update(ev.target);
  });
})();
