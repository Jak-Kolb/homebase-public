/* Memory page (the memory area, read-only): the list, then one memory entry's summary, archive and backups. */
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

  // Said only from 80% on: an archive near its cap needs an agent to shrink it.
  function full(bytes, cap) {
    const pct = Math.round((100 * bytes) / cap);
    return pct < 80 ? "" : "Archive " + pct + "% full";
  }
  function when(iso) {
    const s = (Date.now() - Date.parse(iso)) / 1000;
    if (!(s >= 0)) return iso;
    return s < 3600 ? Math.max(1, Math.round(s / 60)) + " min ago" : s < 86400 ? Math.round(s / 3600) + " h ago"
      : new Date(iso).toLocaleDateString([], { month: "short", day: "numeric" });
  }
  function changed(by, at) { return "<span title='" + esc(at) + "'>" + esc(by) + ", " + esc(when(at)) + "</span>"; }

  async function showList() {
    const data = await api("/api/memory");
    const rows = document.getElementById("handoffRows");
    document.getElementById("handoffEmpty").hidden = (data.memories || data.handoffs).length > 0;
    rows.innerHTML = (data.memories || data.handoffs).map((h) => {
      const notes = [h.state === "open" ? "" : h.state, full(h.archive_bytes, h.archive_cap)].filter(Boolean).join(", ");
      return "<tr><td><a href='/memory?name=" + encodeURIComponent(h.name) + "' title='" + esc(h.name) + "'>" + esc(h.title || h.name) + "</a>" +
        (notes ? "<br><span class='muted'>" + esc(notes) + "</span>" : "") + "</td><td>" + h.waiting_on_jak.map(esc).join("<br>") + "</td><td class='muted'>" + changed(h.updated_by, h.updated_at) + "</td></tr>";
    }).join("");
  }

  function entryHtml(e) {
    return "<details class='entry'><summary><span>" + esc(e.body.split("\n")[0].slice(0, 160)) + "</span> <span class='muted' title='#" + e.seq + ", " +
      esc(e.kind) + ", " + kb(e.bytes) + "'>" + changed(e.author, e.created_at) + "</span></summary><div class='md'>" + render(e.body) + "</div></details>";
  }

  async function loadArchive(fromSeq) {
    const data = await api("/api/memory/" + encodeURIComponent(name) + "/archive?from_seq=" + fromSeq);
    const box = document.getElementById("archiveEntries");
    box.insertAdjacentHTML("beforeend", data.entries.map(entryHtml).join(""));
    nextSeq = data.next_seq;
    document.getElementById("archiveMore").hidden = nextSeq == null;
  }

  async function showOne() {
    document.getElementById("listView").hidden = true;
    document.getElementById("detailView").hidden = false;
    const data = await api("/api/memory/" + encodeURIComponent(name));
    const h = (data.memory || data.handoff);
    document.getElementById("detailTitle").textContent = h.title || h.name;
    const meta = document.getElementById("detailMeta");
    meta.innerHTML = [esc(h.name), h.state === "open" ? "" : esc(h.state), changed(h.updated_by, h.updated_at)].filter(Boolean).join(", ");
    meta.title = "Revision " + h.revision + ", created by " + h.created_by + " " + when(h.created_at);
    document.getElementById("detailWaiting").hidden = !h.waiting_on_jak.length;
    document.getElementById("waitingList").innerHTML = h.waiting_on_jak.map((w) => "<li>" + esc(w) + "</li>").join("");
    document.getElementById("detailSummary").innerHTML = render(h.summary);
    document.getElementById("archiveMeta").textContent = [h.entries + (h.entries === 1 ? " entry" : " entries") + ", " + kb(h.archive_bytes),
      full(h.archive_bytes, h.archive_cap)].filter(Boolean).join(". ");
    document.getElementById("backups").hidden = !data.backups.length;
    document.getElementById("backupList").innerHTML = data.backups.map((b) =>
      "<li>Backup " + b.id + ": entries " + b.seqs.map((s) => "#" + s).join(", ") + " (" + kb(b.bytes) + "), replaced by " +
      changed(b.author, b.created_at) + "</li>").join("");
    await loadArchive(1);
  }

  document.getElementById("archiveMore").addEventListener("click", () => loadArchive(nextSeq).catch((e) => showError(e.message)));
  (name ? showOne() : showList()).catch((e) => showError(e.message));
})();
