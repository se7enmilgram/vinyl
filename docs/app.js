// Renders docs/catalog.json (written by `vinyl publish` on chombo). No build step.
const $ = (s) => document.querySelector(s);
const norm = (s) => (s || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
// Records are grouped by playing speed (33⅓ / 45); 45s get a badge, 33s none. kind (LP / 7" / 12") is size only.
const rpmOf = (a) => a.rpm || (a.kind === "LP" ? 33 : 45);
const badge = (a) => !a.provisional && rpmOf(a) === 45 ? "45" : "";
const speed = (a) => rpmOf(a) === 45 ? "45 RPM" : "33⅓ RPM";
const state = { q: "", rpm: "", sort: "artist", visitors: false, albums: [], recent: new Map(), provisional: [] };
// provisional = records heard on the turntable that aren't in the catalog yet (a new record mid-side): shown only in
// "Recently played", built from untagged plays in the RSS feed. Catalog entries come from the 5-min sync after a whole
// side is recognised in order; then the plays get tagged and the provisional card gives way to the real one.
// visitor = a record a guest brought to play (not in the collection): hidden unless "Guests' records" is on.   // recent: id -> ms (RSS)

// "Recently played" = the turntable's RSS feed (exact times, live) first; then last_played from plays.json
// (live, rebuilt by the 5-min sync), else catalog.json's copy (refreshed in git about daily).
const playedAt = (a) => state.recent.get(a.id) ?? (a.last_played ? Date.parse(a.last_played + "T00:00") : 0);
function playedText(a) {
  const t = state.recent.get(a.id);
  if (!t) return a.last_played ? esc(a.last_played) : "";
  const d = new Date(t), now = new Date(), day = 864e5;
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  const ago = Math.round((new Date(now.toDateString()) - new Date(d.toDateString())) / day);
  return ago === 0 ? `today, ${time}` : ago === 1 ? `yesterday, ${time}` :
    d.toLocaleDateString([], { weekday: ago < 7 ? "long" : undefined, month: "short", day: "numeric" }) + `, ${time}`;
}

function art(a, cls = "") {
  return a.cover ? `<img class="${cls}" src="${esc(a.cover)}" alt="" loading="lazy">` : `<span aria-hidden="true">${rpmOf(a) === 33 ? "💿" : "🎵"}</span>`;
}

function render() {
  const q = norm(state.q.trim());
  let list = state.albums.filter((a) => (state.visitors || !a.visitor) && (!state.rpm || String(rpmOf(a)) === state.rpm));
  if (state.sort === "recent" && !q && !state.rpm) list = state.provisional.concat(list);   // speed unknown: "All" only
  const songs = [];
  if (q) {
    list = list.filter((a) => {
      const hit = a.tracks.filter((t) => norm(t.title).includes(q));
      hit.forEach((t) => songs.push({ t, a }));
      return hit.length || norm(a.artist).includes(q) || norm(a.title).includes(q) || norm(a.shelf).includes(q);
    });
  }
  const az = (x, y) => norm(x.artist).localeCompare(norm(y.artist)) || (x.year || "").localeCompare(y.year || "");
  const addedAt = (a) => Date.parse(a.added || "") || 0;
  list.sort(state.sort === "recent" ? (x, y) => playedAt(y) - playedAt(x)
    : state.sort === "added" ? (x, y) => addedAt(y) - addedAt(x) || az(x, y)
    : az);

  $("#count").textContent = q
    ? `${songs.length} song${songs.length === 1 ? "" : "s"} · ${list.length} record${list.length === 1 ? "" : "s"} match “${state.q.trim()}”`
    : `${list.length} record${list.length === 1 ? "" : "s"}`;
  $("#songs").hidden = !songs.length;
  $("#songs").innerHTML = songs.slice(0, 50).map(({ t, a }) =>
    `<li>♪ <b>${esc(t.title)}</b> <span>— ${esc(a.artist)}, <i>${esc(a.title)}</i>${badge(a) ? ` (${badge(a)})` : ""}</span></li>`).join("");
  $("#grid").innerHTML = list.map((a) => `
    <button class="rec" data-id="${esc(a.id)}">
      <div class="art">${art(a)}</div>
      <div class="meta"><div class="t">${esc(a.title)}${badge(a) ? `<span class="badge">${badge(a)}</span>` : ""}${a.visitor ? `<span class="badge">guest</span>` : ""}</div>
      <div class="a">${esc(a.artist)}</div><div class="y">${a.provisional ? "▶ not in the catalog yet" : esc(a.year || "")}</div></div>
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

function openProvisional(a) {
  $("#dlg").innerHTML = `
    <button class="close" aria-label="Close">×</button>
    <div class="dhead">${a.cover ? art(a) : ""}<div><h2>${esc(a.title)}</h2>
      <div class="a">${esc(a.artist)}</div>
      <div class="y">▶ Heard on the turntable, not in the catalog yet. A record is added once a whole side has
        been recognised in order; until then the album name is the song service's best guess.</div>
      ${playedText(a) ? `<div class="y">Last played ${playedText(a)}</div>` : ""}</div></div>
    <ol>${a.tracks.map((t) => `<li class="heard">${esc(t.title)}</li>`).join("")}</ol>`;
  $("#dlg").showModal();
}

function open(id) {
  const p = state.provisional.find((x) => x.id === id);
  if (p) return openProvisional(p);
  const a = state.albums.find((x) => x.id === id);
  if (!a) return;
  const tracks = a.tracks.map((t) => `<li class="${t.heard ? "heard" : ""}">${t.n ? `<span class="badge">${esc(t.n)}</span> ` : ""}${esc(t.title)}</li>`).join("");
  $("#dlg").innerHTML = `
    <button class="close" aria-label="Close">×</button>
    <div class="dhead">${a.cover ? art(a) : ""}<div><h2>${esc(a.title)}</h2>
      <div class="a">${esc(a.artist)}${a.year ? " · " + esc(a.year) : ""} · ${speed(a)}</div>
      <div class="y">${a.visitor ? "👤 A guest brought this one to play: it isn't in the collection" : `📍 ${where(a)}`}</div>
      ${playedText(a) ? `<div class="y">Last played ${playedText(a)}</div>` : ""}
      ${a.added ? `<div class="y">Added ${esc(new Date(a.added).toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" }))}</div>` : ""}
      ${a.musicbrainz ? `<div class="y"><a href="${esc(a.musicbrainz)}" style="color:var(--accent)">MusicBrainz</a></div>` : ""}<div class="reqslot" data-id="${esc(a.id)}"></div></div></div>
    <ol>${tracks}</ol>`;
  $("#dlg").showModal();
  if (typeof drawDialogButton === "function") drawDialogButton();
}

document.addEventListener("click", (e) => {
  const rec = e.target.closest(".rec");
  if (rec) return open(rec.dataset.id);
  if (e.target.closest(".close") || e.target === $("#dlg")) return $("#dlg").close();
  const vis = e.target.closest("[data-visitors]");
  if (vis) {
    state.visitors = !state.visitors;
    vis.setAttribute("aria-pressed", state.visitors);
    return render();
  }
  const chip = e.target.closest(".chips button");
  if (chip) {
    chip.parentElement.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", b === chip));
    if ("rpm" in chip.dataset) state.rpm = chip.dataset.rpm;
    if (chip.dataset.sort) state.sort = chip.dataset.sort;
    render();
  }
});
$("#q").addEventListener("input", (e) => { state.q = e.target.value; render(); });

fetch("catalog.json", { cache: "no-cache" })
  .then((r) => r.json())
  .then((cat) => {
    state.albums = cat.albums;
    const guests = cat.albums.filter((a) => a.visitor).length;
    $("#visitors").hidden = !guests;                       // the toggle only appears once a guest record exists
    if (guests) $("#visitors button").textContent = `Guests' records (${guests})`;
    if (typeof loadRecent === "function") { loadPlays(); loadRecent(); }
    $("#foot").innerHTML = `Updated ${esc(cat.generated)} · ♪ = heard on the turntable · <a href="catalog.json" style="color:inherit">catalog.json</a> · <a href="https://db-ip.com" style="color:inherit">IP Geolocation by DB-IP</a>`;
    render();
  })
  .catch(() => { $("#count").textContent = "Couldn't load the catalog."; });

// ---------- Live: now playing, player, listening-party requests ----------
// State comes from the turntable over SSE: a full "state" event on every connection, then "delta"s.
// The server completes each response after ~60 s; the browser reconnects and gets a fresh full state.
const BASE = "https://chombo.tail051b6f.ts.net";
const STREAM = BASE + "/live.mp3", API = BASE + "/api";

// One visit beacon per page load (random id in localStorage, no cookies) -> chombo /beacon -> Loki.
try {
  let v = localStorage.getItem("vb");
  if (!v) { v = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2)); localStorage.setItem("vb", v); }
  navigator.sendBeacon(BASE + "/beacon", JSON.stringify({ v, p: location.pathname + location.hash, r: document.referrer }));
} catch (e) { /* never break the page over a beacon */ }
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

// Player. `playing` = the listener wants audio. If the stream drops (error, server closed it, or silent stall),
// reconnect with backoff (~1, 2, 4, 8, then 15 s, jittered) at the live point; give up after GIVE_UP_MS.
const GIVE_UP_MS = 60000, STALL_MS = 8000;
const rc = { timer: null, attempt: 0, since: 0 };       // reconnect state
let reconnecting = false, lastTime = 0, lastAdvance = 0;
let resumeUntil = 0;   // after giving up, live-feed (SSE) recovery may resume playback until this time
const RESUME_WINDOW_MS = 5 * 60000;

function startStream() {
  audio.src = STREAM + "?t=" + Date.now();                // fresh URL = live point, not a stale buffer
  lastTime = 0; lastAdvance = Date.now();
  audio.play().catch((e) => {
    if (e && e.name === "NotAllowedError") { stopStream(); toast("Tap ▶ to resume."); }   // needs a fresh gesture
    else streamTrouble();
  });
}
function stopStream() {
  playing = reconnecting = false;
  clearTimeout(rc.timer); rc.timer = null; rc.attempt = 0;
  audio.pause(); audio.removeAttribute("src"); audio.load(); // stop downloading
  drawNow();
}
function setPlaying(on) {
  resumeUntil = 0;                                        // an explicit ▶/■ overrides any pending auto-resume
  if (!on) return stopStream();
  playing = true; reconnecting = false; rc.attempt = 0;
  startStream();
  drawNow();
}
function streamTrouble() {
  if (!playing || rc.timer) return;                       // not ours to fix / retry already scheduled
  if (!reconnecting) { reconnecting = true; rc.since = Date.now(); drawNow(); }
  if (Date.now() - rc.since > GIVE_UP_MS) {
    stopStream();
    resumeUntil = Date.now() + RESUME_WINDOW_MS;
    toast("Lost the stream. It'll resume when the connection's back, or press ▶.");
    return;
  }
  const delay = Math.min(1000 * 2 ** rc.attempt, 15000) * (0.8 + Math.random() * 0.4);
  rc.attempt++;
  audio.pause(); audio.removeAttribute("src"); audio.load();
  rc.timer = setTimeout(() => { rc.timer = null; if (playing) startStream(); }, delay);
}
audio.addEventListener("error", streamTrouble);
audio.addEventListener("ended", streamTrouble);            // a live stream only "ends" when the connection closed
audio.addEventListener("playing", () => {
  if (reconnecting) { reconnecting = false; rc.attempt = 0; drawNow(); }
  lastAdvance = Date.now();
});
// The live feed (SSE) and the stream share one path (Funnel → turntable): when the feed comes back,
// the stream very likely can too. Called on every SSE "state" (connect); a no-op unless we're in trouble.
function sseRecovered() {
  if (playing && reconnecting) {                          // retrying: try now instead of waiting out the backoff
    clearTimeout(rc.timer); rc.timer = null; rc.attempt = 0;
    startStream();
  } else if (!playing && Date.now() < resumeUntil) {      // gave up recently: pick up where the listener left off
    resumeUntil = 0; playing = true; reconnecting = true; rc.since = Date.now(); rc.attempt = 0;
    startStream(); drawNow();
  }
}

// Silent stalls (dead TCP through a proxy often raises no error): position stops advancing.
setInterval(() => {
  if (!playing || rc.timer || audio.paused && !reconnecting) return;
  if (audio.currentTime !== lastTime) { lastTime = audio.currentTime; lastAdvance = Date.now(); return; }
  if (Date.now() - lastAdvance > STALL_MS) streamTrouble();
}, 2000);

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
      <div class="from">${from ? from + " · " : ""}${playing ? (reconnecting ? "reconnecting…" : "listening") : "press ▶ to listen"}</div></div></div>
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
  if (!live || !live.party || state.albums.find((x) => x.id === id)?.visitor) { slot.innerHTML = ""; return; }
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

// We own reconnection instead of trusting EventSource's built-in retry: browsers differ, and Chrome was seen
// going silent (no error, no open) on a retry after an outage. Every error — including the server's planned
// ~60 s cycle end — closes the source and reconnects with backoff (~1 s doubling to 30 s, jittered);
// an attempt that hasn't delivered "state" within 10 s is treated as stuck.
let es = null, lastMsg = 0, backoff = 1000, retryTimer = null, openTimer = null;
function seen() { lastMsg = Date.now(); backoff = 1000; clearTimeout(openTimer); openTimer = null; }
function retryLater() {
  if (es) { es.onerror = null; es.close(); es = null; }
  clearTimeout(openTimer); openTimer = null;
  clearTimeout(retryTimer);
  retryTimer = setTimeout(connect, backoff * (0.8 + Math.random() * 0.4));
  backoff = Math.min(backoff * 2, 30000);
}
function connect() {
  clearTimeout(retryTimer); retryTimer = null;
  if (es) { es.onerror = null; es.close(); }
  lastMsg = Date.now();                                   // give the new connection a full watchdog window
  es = new EventSource(API + "/events");
  clearTimeout(openTimer);
  openTimer = setTimeout(retryLater, 10000);              // no full state within 10 s: this attempt is stuck
  es.addEventListener("state", (e) => { live = JSON.parse(e.data); seen(); trackChanged(); drawNow(); drawDialogButton(); drawListenersDialog(); sseRecovered(); });
  es.addEventListener("delta", (e) => { if (live) { applyDelta(JSON.parse(e.data)); trackChanged(); drawNow(); drawDialogButton(); drawListenersDialog(); } seen(); });
  es.addEventListener("ping", seen);
  es.onerror = retryLater;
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

// ---------- Recently played: composed from the turntable's RSS feed ----------
// Each <item> names its catalog record in <vinyl:record>. Re-read on load, a few seconds after every new
// track (vinyl-id logs the play before it announces it), and every 5 min. Last-Modified makes re-reads cheap.
const RECENT = BASE + "/recent.rss", RSS_NS = "https://se7enmilgram.github.io/vinyl/#rss";
const MEDIA_NS = "http://search.yahoo.com/mrss/";
const mainArtist = (s) => norm(s).split(/\s*(?:&|,|\+|\band\b|\bfeat\.?|\bft\.?|\bwith\b|\bx\b)\s*/)[0].trim();
const GROUP_GAP_MS = 30 * 60000;          // plays further apart than this are separate sessions

// Untagged plays -> one provisional card per run of the same (main) artist, oldest first; a tagged play ends a run.
function provisionalFrom(items) {
  const groups = [];
  let cur = null;
  for (const it of [...items].sort((a, b) => a.t - b.t)) {
    if (it.record) { cur = null; continue; }
    const key = mainArtist(it.artist);
    if (!key || /^unknown/i.test(it.title)) continue;
    if (!cur || cur.key !== key || it.t - cur.last > GROUP_GAP_MS) groups.push(cur = { key, items: [], last: 0 });
    cur.items.push(it);
    cur.last = it.t;
  }
  const mode = (xs) => { const n = new Map(); xs.forEach((x) => x && n.set(x, (n.get(x) || 0) + 1)); let best = null;
    for (const [k, v] of n) if (!best || v >= best[1]) best = [k, v]; return best?.[0]; };
  return groups.map((g) => {
    const album = mode(g.items.map((x) => x.album));
    const artist = g.items.find((x) => norm(x.artist) === g.key)?.artist || g.items[0].artist;
    const withArt = [...g.items].reverse();
    const seen = new Set();
    return {
      id: "live:" + g.items[0].t, provisional: true, artist, title: album || "Unknown record",
      cover: (withArt.find((x) => x.album === album && x.image) || withArt.find((x) => x.image))?.image || null,
      tracks: g.items.filter((x) => !seen.has(norm(x.title)) && seen.add(norm(x.title))).map((x) => ({ title: x.title, heard: true })),
      last: g.last,
    };
  });
}
let recentSig = "", lastTrack;
async function loadRecent() {
  try {
    const r = await fetch(RECENT, { cache: "no-cache" });
    if (!r.ok) return;
    const doc = new DOMParser().parseFromString(await r.text(), "application/xml");
    const m = new Map(), items = [];
    const ns = (it, n) => it.getElementsByTagNameNS(RSS_NS, n)[0]?.textContent;
    for (const it of doc.getElementsByTagName("item")) {
      const id = ns(it, "record");
      const t = Date.parse(it.getElementsByTagName("pubDate")[0]?.textContent || "");
      if (!t) continue;
      if (id && !(m.get(id) >= t)) m.set(id, t);
      items.push({ t, record: id, artist: ns(it, "artist") || "", title: ns(it, "title") || "", album: ns(it, "album"),
                   image: it.getElementsByTagNameNS(MEDIA_NS, "thumbnail")[0]?.getAttribute("url") });
    }
    const prov = provisionalFrom(items);
    const sig = [...m].join() + "|" + prov.map((p) => p.id + p.tracks.length + p.title).join();
    if (sig === recentSig) return;
    recentSig = sig;
    prov.forEach((p) => m.set(p.id, p.last));
    state.recent = m;
    state.provisional = prov;
    if (state.sort === "recent" && state.albums.length) render();
  } catch (e) { /* feed unreachable: catalog dates still sort */ }
}
// Play data (last played, ♪ heard tracks) is served live (Funnel /plays.json) so plays don't need a git publish.
// catalog.json still carries a (daily) copy, which stays the fallback when the feed is unreachable.
let playsSig = "";
async function loadPlays() {
  try {
    const r = await fetch(BASE + "/plays.json", { cache: "no-cache" });
    if (!r.ok) return;
    const p = await r.json(), sig = JSON.stringify(p.records);
    if (sig === playsSig) return;
    playsSig = sig;
    for (const a of state.albums) {
      const x = p.records[a.id];
      if (!x) continue;
      if (x.last_played && x.last_played > (a.last_played || "")) a.last_played = x.last_played;
      if (x.ntracks === a.tracks.length) x.heard.forEach((i) => { a.tracks[i].heard = true; });
    }
    render();
  } catch (e) { /* unreachable: catalog.json's copy stands */ }
}
function trackChanged() {
  const k = live?.playing ? `${live.playing.artist}|${live.playing.title}` : "";
  if (lastTrack !== undefined && k && k !== lastTrack) setTimeout(loadRecent, 3000);
  lastTrack = k;
}
setInterval(loadRecent, 5 * 60000);
setInterval(loadPlays, 5 * 60000);
