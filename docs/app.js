// Renders docs/catalog.json (written by `vinyl publish` on chombo). No build step.
const $ = (s) => document.querySelector(s);
const norm = (s) => (s || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const state = { q: "", kind: "", sort: "artist", albums: [] };

function art(a, cls = "") {
  return a.cover ? `<img class="${cls}" src="${esc(a.cover)}" alt="" loading="lazy">` : `<span aria-hidden="true">${a.kind === '7"' ? "🎵" : "💿"}</span>`;
}

function render() {
  const q = norm(state.q.trim());
  let list = state.albums.filter((a) => !state.kind || a.kind === state.kind);
  const songs = [];
  if (q) {
    list = list.filter((a) => {
      const hit = a.tracks.filter((t) => norm(t.title).includes(q));
      hit.forEach((t) => songs.push({ t, a }));
      return hit.length || norm(a.artist).includes(q) || norm(a.title).includes(q) || norm(a.shelf).includes(q);
    });
  }
  list.sort(state.sort === "recent"
    ? (x, y) => (y.last_played || "").localeCompare(x.last_played || "")
    : (x, y) => norm(x.artist).localeCompare(norm(y.artist)) || (x.year || "").localeCompare(y.year || ""));

  $("#count").textContent = q
    ? `${songs.length} song${songs.length === 1 ? "" : "s"} · ${list.length} record${list.length === 1 ? "" : "s"} match “${state.q.trim()}”`
    : `${list.length} record${list.length === 1 ? "" : "s"}`;
  $("#songs").hidden = !songs.length;
  $("#songs").innerHTML = songs.slice(0, 50).map(({ t, a }) =>
    `<li>♪ <b>${esc(t.title)}</b> <span>— ${esc(a.artist)}, <i>${esc(a.title)}</i>${a.kind === '7"' ? " (45)" : ""}</span></li>`).join("");
  $("#grid").innerHTML = list.map((a) => `
    <button class="rec" data-id="${esc(a.id)}">
      <div class="art">${art(a)}</div>
      <div class="meta"><div class="t">${esc(a.title)}${a.kind === '7"' ? '<span class="badge">45</span>' : ""}</div>
      <div class="a">${esc(a.artist)}</div><div class="y">${esc(a.year || "")}</div></div>
    </button>`).join("");
}

// "Shelf · between X and Y": neighbours are the quickest way to find a spine.
function where(a) {
  if (!a.shelf) return "Not shelved yet";
  const row = state.albums.filter((x) => x.shelf === a.shelf).sort((x, y) => x.shelf_pos - y.shelf_pos);
  const i = row.findIndex((x) => x.id === a.id);
  const name = (x) => `<i>${esc(x.title)}</i>`;
  const l = row[i - 1], r = row[i + 1];
  const near = l && r ? `between ${name(l)} and ${name(r)}` : l ? `after ${name(l)} (end of shelf)` : r ? `before ${name(r)} (start of shelf)` : "";
  return `${esc(a.shelf)}${near ? " · " + near : ""}`;
}

function open(id) {
  const a = state.albums.find((x) => x.id === id);
  if (!a) return;
  const tracks = a.tracks.map((t) => `<li class="${t.heard ? "heard" : ""}">${t.n ? `<span class="badge">${esc(t.n)}</span> ` : ""}${esc(t.title)}</li>`).join("");
  $("#dlg").innerHTML = `
    <button class="close" aria-label="Close">×</button>
    <div class="dhead">${a.cover ? art(a) : ""}<div><h2>${esc(a.title)}</h2>
      <div class="a">${esc(a.artist)}${a.year ? " · " + esc(a.year) : ""} · ${a.kind === '7"' ? "45" : "LP"}</div>
      <div class="y">📍 ${where(a)}</div>
      ${a.last_played ? `<div class="y">Last played ${esc(a.last_played)}</div>` : ""}
      ${a.musicbrainz ? `<div class="y"><a href="${esc(a.musicbrainz)}" style="color:var(--accent)">MusicBrainz</a></div>` : ""}<div class="reqslot" data-id="${esc(a.id)}"></div></div></div>
    <ol>${tracks}</ol>`;
  $("#dlg").showModal();
  if (typeof drawDialogButton === "function") drawDialogButton();
}

document.addEventListener("click", (e) => {
  const rec = e.target.closest(".rec");
  if (rec) return open(rec.dataset.id);
  if (e.target.closest(".close") || e.target === $("#dlg")) return $("#dlg").close();
  const chip = e.target.closest(".chips button");
  if (chip) {
    chip.parentElement.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b === chip));
    if ("kind" in chip.dataset) state.kind = chip.dataset.kind;
    if (chip.dataset.sort) state.sort = chip.dataset.sort;
    render();
  }
});
$("#q").addEventListener("input", (e) => { state.q = e.target.value; render(); });

fetch("catalog.json", { cache: "no-cache" })
  .then((r) => r.json())
  .then((cat) => {
    state.albums = cat.albums;
    $("#foot").innerHTML = `Updated ${esc(cat.generated)} · ♪ = heard on the turntable · <a href="catalog.json" style="color:inherit">catalog.json</a> · <a href="https://db-ip.com" style="color:inherit">IP Geolocation by DB-IP</a>`;
    render();
  })
  .catch(() => { $("#count").textContent = "Couldn't load the catalog."; });

// ---------- Live: now playing, player, listening-party requests ----------
// State comes from the turntable over SSE: a full "state" event on every connection, then "delta"s.
// The server completes each response after ~60 s; the browser reconnects and gets a fresh full state.
const BASE = "https://chombo.tail051b6f.ts.net";
const STREAM = BASE + "/live.mp3", API = BASE + "/api";
const audio = new Audio();
audio.preload = "none";
let playing = false;
let live = null;                       // current server state; null = unknown / unreachable

const voter = localStorage.vinylVoter ||
  (localStorage.vinylVoter = crypto.randomUUID ? crypto.randomUUID() : Math.random().toString(36).slice(2) + Date.now().toString(36));
function votedSet() {
  try { const v = JSON.parse(localStorage.vinylVoted || "{}"); return v.p === live?.party_id ? v.ids : []; } catch { return []; }
}
const hasVoted = (id) => votedSet().includes(id);
function markVoted(id) {
  const ids = votedSet();
  if (!ids.includes(id)) ids.push(id);
  localStorage.vinylVoted = JSON.stringify({ p: live?.party_id, ids });
}

function setPlaying(on) {
  playing = on;
  if (on) { audio.src = STREAM + "?t=" + Date.now(); audio.play().catch(() => setPlaying(false)); }  // fresh = live, not stale buffer
  else { audio.pause(); audio.removeAttribute("src"); audio.load(); }                          // stop downloading
  drawNow();
}
audio.addEventListener("error", () => { if (playing) setPlaying(false); });

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg; t.hidden = false;
  clearTimeout(toast.timer); toast.timer = setTimeout(() => (t.hidden = true), 3000);
}

async function send(path, id) {
  try {
    const r = await fetch(API + path, { method: "POST", headers: { "Content-Type": "application/json" },
                                        body: JSON.stringify({ album: id, voter }) });
    const j = await r.json();
    if (j.ok) markVoted(id);
    toast(j.message);
    drawNow(); drawDialogButton();
  } catch { toast("Couldn't reach the turntable."); }
}

// "🎧 3 listening" opens a live-updating popup of coarse listener places (GeoIP on the turntable; never IPs).
function listenersText(n) {
  if (!n || !n.listeners) return "";
  return ` <button class="ln" type="button" data-listeners>· 🎧 ${n.listeners} listening</button>`;
}

function drawListenersDialog(open = false) {
  const dlg = $("#dlg");
  if (!open && !(dlg.open && dlg.querySelector(".listeners"))) return;   // only refresh our own popup
  const n = live, total = (n && n.listeners) || 0, where = (n && n.where) || [];
  const rows = where.map((x) => `<li><span>${esc(x.place)}</span><b>${x.n}</b></li>`).join("");
  dlg.innerHTML = `<button class="close" aria-label="Close">×</button>
    <div class="listeners"><h2>🎧 ${total} listening now</h2>
      ${rows ? `<ul class="places">${rows}</ul>` : `<p class="from">${total ? "Locations unavailable." : "Nobody is listening right now."}</p>`}
      <p class="from">Approximate locations, based on IP address. Addresses are never shown.</p></div>`;
  if (open && !dlg.open) dlg.showModal();
}

function drawNow() {
  const box = $("#now"), n = live;
  const party = !!(n && n.party), on = !!(n && n.live);
  if (!playing && !on && !party) { box.hidden = true; return; }
  const p = on && n.playing && !/^unknown/i.test(n.playing.title || "") ? n.playing : null;
  let line = on ? "Live from the turntable" : "Between records", from = "", cover = "";
  if (p) {
    line = `${p.artist} – ${p.title}`;
    const a = state.albums.find((x) => norm(x.title) === norm(p.album) && norm(x.artist).includes(norm(p.artist).split(" ")[0]));
    if (p.album) from = `from <i>${esc(p.album)}</i>`;
    cover = (a && a.cover) || p.image || "";
  }
  const reqs = party ? n.requests.map((r) => {
    const a = state.albums.find((x) => x.id === r.id), v = hasVoted(r.id);
    return `<li><button class="rq" data-open="${esc(r.id)}">${a && a.cover ? `<img src="${esc(a.cover)}" alt="">` : "<span>💿</span>"}
        <span><b>${esc(r.title)}</b><br><small>${esc(r.artist)}</small></span></button>
      <button class="up" data-up="${esc(r.id)}" aria-pressed="${v}" ${v ? "disabled" : ""} aria-label="Upvote ${esc(r.title)}">▲ ${r.votes}</button></li>`;
  }).join("") : "";
  box.innerHTML = `<div class="nowtop">
      <button class="play" type="button" aria-label="${playing ? "Stop" : "Listen live"}">${playing ? "■" : "▶"}</button>
      ${cover ? `<img src="${esc(cover)}" alt="">` : '<span style="font-size:2rem">📀</span>'}
      <div><div class="live">${on ? "🔴 ON THE TURNTABLE NOW" : "🎉 LISTENING PARTY"}${listenersText(n)}</div><div class="np">${esc(line)}</div>
      <div class="from">${from ? from + " · " : ""}${playing ? "listening" : "press ▶ to listen"}</div></div></div>
    ${party ? `<div class="reqs"><div class="rh">Requests</div>
      ${reqs ? `<ol>${reqs}</ol>` : `<p class="from">No requests yet. Tap any record below to request it.</p>`}</div>` : ""}`;
  box.querySelector(".play").onclick = () => setPlaying(!playing);
  box.hidden = false;
}

// The "Request" button inside an open record dialog follows live state too.
function drawDialogButton() {
  const slot = $("#dlg .reqslot");
  if (!slot) return;
  const id = slot.dataset.id;
  if (!live || !live.party) { slot.innerHTML = ""; return; }
  const r = live.requests.find((x) => x.id === id), v = hasVoted(id);
  slot.innerHTML = `<button class="reqbtn" data-req="${esc(id)}" ${v ? "disabled" : ""}>${
    v ? (r ? `✓ You're in (${r.votes} vote${r.votes === 1 ? "" : "s"})` : "✓ Requested") :
    r ? `▲ Upvote this request (${r.votes})` : "🙋 Request this record"}</button>`;
}

function applyDelta(d) {
  Object.assign(live, d.set || {});
  if (d.requests) {
    const m = new Map(live.requests.map((r) => [r.id, r]));
    (d.requests.remove || []).forEach((id) => m.delete(id));
    (d.requests.upsert || []).forEach((r) => m.set(r.id, r));
    live.requests = [...m.values()].sort((a, b) => b.votes - a.votes || a.at - b.at);
  }
}

let es = null, lastMsg = 0, backoff = 2000, retryTimer = null;
function seen() { lastMsg = Date.now(); backoff = 2000; }
function connect() {
  clearTimeout(retryTimer);
  if (es) es.close();
  lastMsg = Date.now();                                   // give the new connection a full watchdog window
  es = new EventSource(API + "/events");
  es.addEventListener("state", (e) => { live = JSON.parse(e.data); seen(); drawNow(); drawDialogButton(); drawListenersDialog(); });
  es.addEventListener("delta", (e) => { if (live) { applyDelta(JSON.parse(e.data)); drawNow(); drawDialogButton(); drawListenersDialog(); } seen(); });
  es.addEventListener("ping", seen);
  es.onerror = () => {
    // CONNECTING = the planned ~60 s cycle or a blip: the browser retries by itself (server says retry: 2000).
    // CLOSED = the browser gave up (HTTP error / bad response): retry ourselves with backoff.
    if (es.readyState === EventSource.CLOSED) {
      retryTimer = setTimeout(connect, backoff);
      backoff = Math.min(backoff * 2, 60000);
    }
  };
}
// Watchdog: pings arrive every 15 s; 45 s of silence = dead connection (sleeping phone, dropped NAT).
setInterval(() => {
  if (Date.now() - lastMsg > 45000) { live = null; drawNow(); drawDialogButton(); connect(); }
}, 10000);
document.addEventListener("visibilitychange", () => { if (!document.hidden && Date.now() - lastMsg > 20000) connect(); });

document.addEventListener("click", (e) => {
  if (e.target.closest("[data-listeners]")) return drawListenersDialog(true);
  const up = e.target.closest("[data-up]");
  if (up) return send("/vote", up.dataset.up);
  const req = e.target.closest("[data-req]");
  if (req) return send("/request", req.dataset.req);
  const o = e.target.closest("[data-open]");
  if (o) return open(o.dataset.open);
});
connect();
