/* chat_markdown.js: chat answers as Claude/ChatGPT show them: Markdown plus LaTeX math (KaTeX).
   Shared by the Study Hub Ask widget and ML Practice studio (the same file is copied into both).
   Classic script, no inline code (CSP script-src 'self'); sets window.ChatMarkdown.

   Math is pulled out of the text BEFORE Markdown runs, so Markdown can't eat its backslashes
   (marked turns "\[" into "[" and "\(" into "(", which is how raw "[ B = \log_2 ... ]" reached the
   page), then each piece is rendered by KaTeX and put back after the HTML is sanitized (DOMPurify).
   Accepted forms: $...$, $$...$$, \(...\), \[...\], \begin{env}...\end{env}, and the bare forms
   models sometimes emit: a line that is only "[ ... ]" with LaTeX inside, and "( ... )" wrapping a
   LaTeX command. Code spans and fenced code are left alone.

   While an answer streams, math whose closing delimiter hasn't arrived yet is held back (a faint
   ellipsis) instead of flashing half-typed LaTeX; the final render shows it as text if it never
   closes. KaTeX output is cached, so re-rendering every frame stays cheap. */
(function (root) {
  "use strict";

  var OPEN = "\uE000";
  var CLOSE = "\uE001";
  var HOLE = /\uE000(\d+)\uE001/g;
  var CMD = /\\[a-zA-Z]+/;
  var MAX_INLINE = 400;
  var cache = new Map();
  var CACHE_MAX = 500;

  function escapeHtml(text) {
    return String(text).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function katexHtml(tex, display) {
    var key = (display ? "D:" : "I:") + tex;
    var hit = cache.get(key);
    if (hit !== undefined) return hit;
    var html = null;
    if (root.katex && typeof root.katex.renderToString === "function") {
      try {
        html = root.katex.renderToString(tex, {
          displayMode: display,
          throwOnError: false,
          strict: "ignore",
          trust: false,
          maxSize: 50,
          maxExpand: 1000,
          output: "htmlAndMathml",
        });
      } catch (_) {
        html = null;
      }
    }
    if (html === null) {
      html = '<code class="cm-math-raw">' + escapeHtml(display ? "$$" + tex + "$$" : "$" + tex + "$") + "</code>";
    } else if (display) {
      html = '<div class="cm-math-block">' + html + "</div>";
    }
    if (cache.size >= CACHE_MAX) cache.delete(cache.keys().next().value);
    cache.set(key, html);
    return html;
  }

  function isSpace(ch) {
    return ch === " " || ch === "\t" || ch === "\n" || ch === "\r";
  }

  // Index of the first unescaped `needle` at or after `from`, or -1.
  function findClose(text, needle, from, stopAtBlankLine) {
    var i = from;
    while (i < text.length) {
      var j = text.indexOf(needle, i);
      if (j === -1) return -1;
      if (stopAtBlankLine) {
        var gap = text.slice(from, j);
        if (/\n[ \t]*\n/.test(gap)) return -1;
      }
      var slashes = 0;
      for (var k = j - 1; k >= 0 && text[k] === "\\"; k--) slashes++;
      if (needle.charAt(0) === "\\" || slashes % 2 === 0) return j;
      i = j + 1;
    }
    return -1;
  }

  function atLineStart(text, i) {
    var k = i - 1;
    while (k >= 0 && (text[k] === " " || text[k] === "\t")) k--;
    return k < 0 || text[k] === "\n" || text[k] === ">";
  }

  // Pull math out of one stretch of non-code text. Returns the text with placeholders.
  function protectText(text, items, streaming) {
    var out = "";
    var i = 0;
    var n = text.length;

    function hole(tex, display) {
      items.push({ tex: tex, display: display });
      return OPEN + (items.length - 1) + CLOSE;
    }
    function pending() {
      items.push({ pending: true });
      return OPEN + (items.length - 1) + CLOSE;
    }

    while (i < n) {
      var ch = text[i];
      var next = text[i + 1];

      // Inline code: copy verbatim.
      if (ch === "`") {
        var run = 1;
        while (text[i + run] === "`") run++;
        var fence = text.substr(i, run);
        var end = text.indexOf(fence, i + run);
        while (end !== -1 && text[end + run] === "`") end = text.indexOf(fence, end + run + 1);
        if (end === -1) {
          out += fence;
          i += run;
        } else {
          out += text.slice(i, end + run);
          i = end + run;
        }
        continue;
      }

      if (ch === "\\") {
        if (next === "$") {
          out += "\\$";
          i += 2;
          continue;
        }
        if (next === "(" || next === "[") {
          var closer = next === "(" ? "\\)" : "\\]";
          var c = findClose(text, closer, i + 2, false);
          if (c !== -1) {
            out += hole(text.slice(i + 2, c).trim(), next === "[");
            i = c + 2;
          } else if (streaming) {
            out += pending();
            i = n;
          } else {
            out += text.slice(i, i + 2);
            i += 2;
          }
          continue;
        }
        var env = /^\\begin\{([a-zA-Z]+\*?)\}/.exec(text.slice(i, i + 40));
        if (env) {
          var endTag = "\\end{" + env[1] + "}";
          var e = text.indexOf(endTag, i + env[0].length);
          if (e !== -1) {
            out += hole(text.slice(i, e + endTag.length), true);
            i = e + endTag.length;
          } else if (streaming) {
            out += pending();
            i = n;
          } else {
            out += env[0];
            i += env[0].length;
          }
          continue;
        }
        out += text.slice(i, i + 2);
        i += 2;
        continue;
      }

      if (ch === "$") {
        if (next === "$") {
          var d = findClose(text, "$$", i + 2, false);
          if (d !== -1) {
            out += hole(text.slice(i + 2, d).trim(), true);
            i = d + 2;
          } else if (streaming) {
            out += pending();
            i = n;
          } else {
            out += "$$";
            i += 2;
          }
          continue;
        }
        // $...$: no space just inside either dollar, and the closing one not followed by a digit,
        // so "$5 and $10" stays money.
        if (next !== undefined && !isSpace(next)) {
          var j = i + 1;
          var found = -1;
          while (j < n && j - i <= MAX_INLINE) {
            j = findClose(text, "$", j, true);
            if (j === -1) break;
            if (text[j + 1] === "$") {
              j += 2;
              continue;
            }
            if (!isSpace(text[j - 1]) && !/[0-9]/.test(text[j + 1] || "")) {
              found = j;
              break;
            }
            j += 1;
          }
          if (found !== -1 && found > i + 1) {
            out += hole(text.slice(i + 1, found), false);
            i = found + 1;
            continue;
          }
        }
        out += ch;
        i += 1;
        continue;
      }

      // Bare display math: "[ ... ]" alone on a line, or "[" and "]" on lines of their own.
      if (ch === "[" && atLineStart(text, i)) {
        var lineEnd = text.indexOf("\n", i);
        if (lineEnd === -1) lineEnd = n;
        var line = text.slice(i, lineEnd);
        var one = /^\[\s+([\s\S]*\S)\s+\]\s*$/.exec(line);
        if (one && CMD.test(one[1]) && line.indexOf("](") === -1) {
          out += hole(one[1], true);
          i = lineEnd;
          continue;
        }
        if (/^\[\s*$/.test(line)) {
          var rest = text.slice(lineEnd);
          var m = /\n[ \t]*\][ \t]*(?=\n|$)/.exec(rest);
          if (m && CMD.test(rest.slice(0, m.index))) {
            out += hole(rest.slice(0, m.index).trim(), true);
            i = lineEnd + m.index + m[0].length;
            continue;
          }
          if (!m && streaming && lineEnd < n) {
            out += pending();
            i = n;
            continue;
          }
        }
      }

      // Bare "[ \cmd ... ]" inside a line (spaces just inside the brackets, not a link).
      if (ch === "[" && next === " ") {
        var rb = text.indexOf(" ]", i + 1);
        var nl = text.indexOf("\n", i);
        if (rb !== -1 && (nl === -1 || rb < nl) && rb - i <= MAX_INLINE && text[rb + 2] !== "(") {
          var body = text.slice(i + 1, rb).trim();
          if (CMD.test(body) && body.indexOf("](") === -1) {
            out += hole(body, false);
            i = rb + 2;
            continue;
          }
        }
      }

      // Bare inline math: "( \cmd ... )" with balanced parentheses on one line, not a link target.
      if (ch === "(" && (i === 0 || /[\s(:;,]/.test(text[i - 1]))) {
        var depth = 0;
        var k = i;
        var stop = Math.min(n, i + MAX_INLINE);
        var match = -1;
        for (; k < stop; k++) {
          var ck = text[k];
          if (ck === "\n") break;
          if (ck === "(") depth++;
          else if (ck === ")") {
            depth--;
            if (depth === 0) {
              match = k;
              break;
            }
          }
        }
        if (match !== -1) {
          var inner = text.slice(i + 1, match);
          var trimmed = inner.trim();
          if (CMD.test(trimmed) && /^\\[a-zA-Z]/.test(trimmed) && !/[$`]/.test(trimmed) && !/https?:/.test(trimmed)) {
            out += hole(trimmed, false);
            i = match + 1;
            continue;
          }
        }
      }

      out += ch;
      i += 1;
    }
    return out;
  }

  // Split out fenced code blocks (left untouched), protect math in the rest.
  function protect(src, streaming) {
    var items = [];
    var lines = src.split("\n");
    var out = [];
    var buf = [];
    var fence = null;
    function flush() {
      if (buf.length) out.push(protectText(buf.join("\n"), items, streaming));
      buf = [];
    }
    for (var li = 0; li < lines.length; li++) {
      var line = lines[li];
      var f = /^\s*(`{3,}|~{3,})/.exec(line);
      if (fence) {
        out.push(line);
        if (f && f[1].charAt(0) === fence.charAt(0) && f[1].length >= fence.length && /^\s*[`~]+\s*$/.test(line)) fence = null;
        continue;
      }
      if (f) {
        flush();
        fence = f[1];
        out.push(line);
        continue;
      }
      buf.push(line);
    }
    flush();
    return { text: out.join("\n"), items: items };
  }

  var PURIFY = {
    USE_PROFILES: { html: true },
    FORBID_TAGS: ["style", "img", "form", "input", "button", "textarea", "select", "iframe", "svg", "math"],
    FORBID_ATTR: ["style"],
  };

  /* render(src, { parse, streaming }) -> sanitized HTML string.
     parse: the caller's Markdown-to-HTML function (its marked instance, with its own rules). */
  function render(src, opts) {
    opts = opts || {};
    var prot = protect(String(src == null ? "" : src), Boolean(opts.streaming));
    var parse = opts.parse || function (t) { return "<p>" + escapeHtml(t) + "</p>"; };
    var html = parse(prot.text);
    if (root.DOMPurify && typeof root.DOMPurify.sanitize === "function") {
      html = root.DOMPurify.sanitize(html, PURIFY);
    } else {
      // No sanitizer loaded: fall back to plain text rather than trust the HTML.
      html = "<p>" + escapeHtml(prot.text).replace(/\n/g, "<br>") + "</p>";
    }
    return html.replace(HOLE, function (_, idx) {
      var item = prot.items[Number(idx)];
      if (!item) return "";
      if (item.pending) return '<span class="cm-math-pending" aria-hidden="true">\u2026</span>';
      return katexHtml(item.tex, item.display);
    });
  }

  // Syntax-highlight fenced code with highlight.js, when it's loaded.
  function highlight(el) {
    var hljs = root.hljs;
    if (!hljs || !el) return;
    if (!highlight.configured && hljs.configure) {
      hljs.configure({ ignoreUnescapedHTML: true });
      highlight.configured = true;
    }
    Array.prototype.forEach.call(el.querySelectorAll("pre code"), function (code) {
      if (code.dataset.highlighted) return;
      var lang = /language-([\w+#-]+)/.exec(code.className || "");
      if (lang && !hljs.getLanguage(lang[1])) code.className = "";
      try {
        hljs.highlightElement(code);
      } catch (_) {
        /* leave it plain */
      }
    });
  }

  root.ChatMarkdown = { render: render, highlight: highlight, protect: protect, version: 1 };
})(typeof window !== "undefined" ? window : globalThis);
