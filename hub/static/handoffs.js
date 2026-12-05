/* Handoffs page (admin only, read-only): the list, then one handoff's summary, archive and backups. */
(function () {
  const errorBox = document.getElementById("handoffError");
  const params = new URLSearchParams(location.search);
  const name = params.get("name");
  let nextSeq = null;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  }
  function showError(msg) { errorBox.textContent = msg; errorBox.hidden = !msg; }
  function kb(n) { return n < 1024 ? n + " B" : (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KiB"; }
  function tokens(n) { return "~" + Math.round(n / 4000) + "k tokens"; }

  // Markdown without running anything in it: raw HTML shows as text, no images, only http(s) links.
  let md = null;
  if (typeof marked !== "undefined" && marked.Marked) {
    md = new marked.Marked({ gfm: true, breaks: true });
    md.use({ renderer: {
      html: (token) => esc(token && token.text ? token.text : ""),
      image: (token) => esc(token && token.text ? token.text : ""),
      link: function (token) {
        if (token && /^https?:\/\//i.test(token.href)) return false;
        return this.parser.parseInline(token && token.tokens ? token.tokens : []);
      },
    } });
  }
  function render(text) { return md ? md.parse(text || "") : "<pre>" + esc(text) + "</pre>"; }

  async function api(path) {
    const resp = await fetch(path, { credentials: "same-origin" });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) throw new Error(data.error || "Request failed (" + resp.status + ")");
    return data;
  }

  function bar(bytes, cap) {
    const pct = Math.min(100, Math.round((100 * bytes) / cap));
    return '<span title="' + bytes.toLocaleString() + " of " + cap.toLocaleString() + ' bytes">' +
      '<span style="display:inline-block;width:6em;height:.6em;border:1px solid currentColor;vertical-align:middle">' +
      '<span style="display:block;height:100%;width:' + pct + '%;background:currentColor"></span></span> ' +
      kb(bytes) + " (" + tokens(bytes) + ")</span>";
  }

  async function showList() {
    const data = await api("/api/handoffs");
    const rows = document.getElementById("handoffRows");
    document.getElementById("handoffEmpty").hidden = data.handoffs.length > 0;
    rows.innerHTML = data.handoffs.map((h) =>
      "<tr><td><a href='/handoffs?name=" + encodeURIComponent(h.name) + "'>" + esc(h.name) + "</a><br><span class='muted'>" +
      esc(h.title) + "</span></td><td>" + esc(h.state) + "</td><td>" + esc(h.updated_by) + "<br><span class='muted'>" +
      esc(h.updated_at) + "</span></td><td>" + (h.waiting_on_jak.length || "") + "</td><td>" + kb(h.summary_bytes) +
      "</td><td>" + bar(h.archive_bytes, h.archive_cap) + "</td></tr>").join("");
  }

  function entryHtml(e) {
    return "<details class='entry'><summary>#" + e.seq + " · " + esc(e.kind) + " · " + esc(e.author) + " · " +
      esc(e.created_at) + " · " + kb(e.bytes) + " — " + esc(e.body.split("\n")[0].slice(0, 120)) + "</summary>" +
      "<div class='md'>" + render(e.body) + "</div></details>";
  }

  async function loadArchive(fromSeq) {
    const data = await api("/api/handoffs/" + encodeURIComponent(name) + "/archive?from_seq=" + fromSeq);
    const box = document.getElementById("archiveEntries");
    box.insertAdjacentHTML("beforeend", data.entries.map(entryHtml).join(""));
    nextSeq = data.next_seq;
    document.getElementById("archiveMore").hidden = nextSeq == null;
  }

  async function showOne() {
    document.getElementById("listView").hidden = true;
    document.getElementById("detailView").hidden = false;
    const data = await api("/api/handoffs/" + encodeURIComponent(name));
    const h = data.handoff;
    document.getElementById("detailTitle").textContent = h.name + ": " + h.title;
    document.getElementById("detailMeta").textContent = "Revision " + h.revision + " · " + h.state + " · created by " +
      h.created_by + " at " + h.created_at + " · updated by " + h.updated_by + " at " + h.updated_at;
    document.getElementById("detailWaiting").hidden = !h.waiting_on_jak.length;
    document.getElementById("waitingList").innerHTML = h.waiting_on_jak.map((w) => "<li>" + esc(w) + "</li>").join("");
    document.getElementById("detailSummary").innerHTML = render(h.summary);
    document.getElementById("archiveMeta").innerHTML = h.entries + " entries · newest #" + (h.newest_seq || "-") + " · " +
      bar(h.archive_bytes, h.archive_cap) + " of the cap";
    document.getElementById("backupList").innerHTML = data.backups.length ? data.backups.map((b) =>
      "<li>Backup " + b.id + ": entries " + b.seqs.map((s) => "#" + s).join(", ") + " (" + kb(b.bytes) + "), replaced by " +
      esc(b.author) + " at " + esc(b.created_at) + "</li>").join("") : "<li class='muted'>None.</li>";
    await loadArchive(1);
  }

  document.getElementById("archiveMore").addEventListener("click", () => loadArchive(nextSeq).catch((e) => showError(e.message)));
  (name ? showOne() : showList()).catch((e) => showError(e.message));
})();
