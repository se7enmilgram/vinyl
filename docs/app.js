// Renders docs/catalog.json (written by `vinyl publish` on chombo). No build step.
const $ = (s) => document.querySelector(s);
const norm = (s) => (s || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
// Records are grouped by playing speed (33⅓ / 45); 45s get a badge, 33s none. kind (LP / 7" / 12") is size only.
const rpmOf = (a) => a.rpm || (a.kind === "LP" ? 33 : 45);
const badge = (a) => !a.provisional && rpmOf(a) === 45 ? "45" : "";
const speed = (a) => rpmOf(a) === 45 ? "45 RPM" : "33⅓ RPM";
const state = { q: "", sort: "artist", f: { speed: [], genre: [], style: [] }, visitors: false,
                albums: [], recent: new Map(), provisional: [] };
// Retail-style facets: tick any number of values; values within a facet are OR'd, facets are AND'd. Counts beside each
// value = what you'd get with that value ticked, given the OTHER facets. Everything lives in the URL
// (?q=&sort=&speed=33&genre=Rock&genre=Jazz&style=…&guests=1), so views are shareable and back-button friendly.
// Speed defaults to 33⅓ (45s hidden) when the URL doesn't say; it shows as an ordinary pill, and removing it or
// "Clear all" shows everything (written as ?speed=all so a reload/share keeps it).
const SORTS = [["artist", "Artist A–Z"], ["genre", "Genre"], ["added", "Date added (newest)"], ["year", "Release year (newest)"],
               ["year-asc", "Release year (oldest)"], ["plays", "Most played"], ["recent", "Recently played"]];
const NOGENRE = "No genre yet";
const FACETS = [
  ["speed", "Speed", (a) => [rpmOf(a) === 45 ? "45" : "33⅓"]],
  ["genre", "Genre", (a) => [a.genre || NOGENRE]],
  ["style", "Style", (a) => a.styles || []],
];
const STYLE_SHOWN = 12;
const DEFAULT_SPEED = ["33⅓"];
const defaultSpeed = () => state.f.speed.length === 1 && state.f.speed[0] === DEFAULT_SPEED[0];
const ui = { closed: new Set(), allStyles: false, ack: new Set() };   // ack = 45s confirmed despite an LP playing
function readURL() {
  const p = new URLSearchParams(location.search);
  state.q = p.get("q") || "";
  state.sort = SORTS.some(([k]) => k === p.get("sort")) ? p.get("sort") : "artist";
  for (const [k] of FACETS) state.f[k] = p.getAll(k).map((v) => (k === "speed" && v === "33" ? "33⅓" : v));
  state.f.speed = state.f.speed.includes("all") ? [] : state.f.speed.length ? state.f.speed : [...DEFAULT_SPEED];
  state.visitors = p.get("guests") === "1";
  $("#q").value = state.q;
}
function writeURL() {
  const p = new URLSearchParams();
  if (state.q.trim()) p.set("q", state.q.trim());
  if (state.sort !== "artist") p.set("sort", state.sort);
  for (const [k] of FACETS) {
    if (k === "speed" && defaultSpeed()) continue;
    if (k === "speed" && !state.f.speed.length) { p.set("speed", "all"); continue; }
    state.f[k].forEach((v) => p.append(k, k === "speed" && v === "33⅓" ? "33" : v));
  }
  if (state.visitors) p.set("guests", "1");
  const qs = p.toString();
  if (qs !== location.search.slice(1)) history.replaceState(null, "", location.pathname + (qs ? "?" + qs : "") + location.hash);
}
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

// Search, entirely in the browser. A query matches a field when, ignoring case/accents/punctuation/spacing,
//   3 = it's a plain substring ("wutang" ~ "Wu‑Tang", "36 chambers"), or
//   2 = every query word starts a word of the field, or
//   1 = every query word is within a small edit distance of a field word, a prefix of one, or two joined words
//       (typos: "wildflwer", "fleetwod", "wutnag"). Allowed edits: 0 for 1-3 letters, 1 for 4-6, 2 for 7+.
// Results rank by best score first, then by the chosen sort.
const squash = (s) => norm(s).replace(/[^a-z0-9]+/g, "");
const words = (s) => norm(s).split(/[^a-z0-9]+/).filter(Boolean);
const tol = (n) => (n <= 3 ? 0 : n <= 6 ? 1 : 2);
function lev(a, b, max) {                       // Damerau-Levenshtein (adjacent swaps), gives up past max
  if (Math.abs(a.length - b.length) > max) return max + 1;
  let p2 = null, p = Array.from({ length: b.length + 1 }, (_, j) => j);
  for (let i = 1; i <= a.length; i++) {
    const c = [i];
    let low = i;
    for (let j = 1; j <= b.length; j++) {
      let v = Math.min(p[j] + 1, c[j - 1] + 1, p[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
      if (p2 && i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) v = Math.min(v, p2[j - 2] + 1);
      c.push(v);
      low = Math.min(low, v);
    }
    if (low > max) return max + 1;
    p2 = p; p = c;
  }
  return p[b.length];
}
const fzCache = new Map();
function fz(q, text) {
  if (!text) return 0;
  const key = q + "\u0000" + text;
  if (fzCache.has(key)) return fzCache.get(key);
  let s = 0;
  const qs = squash(q), ts = squash(text);
  if (qs && ts.includes(qs)) s = 3;
  else {
    const qw = words(q), tw = words(text);
    const cands = tw.concat(tw.slice(1).map((w, i) => tw[i] + w));        // "wu" + "tang"
    if (qw.length && qw.every((w) => tw.some((t) => t.startsWith(w)))) s = 2;
    else if (qw.length && qw.every((w) => {
      const k = tol(w.length);
      return k && cands.some((t) => lev(w, t, k) <= k || (t.length > w.length && lev(w, t.slice(0, w.length), k) <= k));
    })) s = 1;
  }
  if (fzCache.size > 20000) fzCache.clear();
  fzCache.set(key, s);
  return s;
}
function textHit(a, q, songs) {
  let best = 0;
  for (const t of a.tracks) {
    const v = fz(q, t.title);
    if (v) { if (songs) songs.push({ t, a, s: v }); best = Math.max(best, v); }
  }
  for (const f of [a.artist, a.title, a.shelf, a.genre, ...(a.genres || []), ...(a.styles || [])]) best = Math.max(best, fz(q, f));
  return best;
}
function passes(a, except = "") {
  if (!state.visitors && a.visitor) return false;
  return FACETS.every(([k, , keys]) => k === except || !state.f[k].length || keys(a).some((v) => state.f[k].includes(v)));
}
const anyFilter = () => FACETS.some(([k]) => state.f[k].length && !(k === "speed" && defaultSpeed())) || state.visitors;
function drawFacets(q) {
  let html = "";
  for (const [k, title, keys] of FACETS) {
    const n = new Map();
    for (const a of state.albums) {
      if (!passes(a, k) || (q && !textHit(a, q))) continue;
      for (const v of keys(a)) n.set(v, (n.get(v) || 0) + 1);
    }
    for (const v of state.f[k]) if (!n.has(v)) n.set(v, 0);          // a ticked value stays visible at 0
    let vals = [...n].sort((x, y) => (x[0] === NOGENRE) - (y[0] === NOGENRE) || (k === "speed" ? x[0].localeCompare(y[0]) : y[1] - x[1] || x[0].localeCompare(y[0])));
    if (!vals.length) continue;
    const extra = k === "style" && !ui.allStyles && vals.length > STYLE_SHOWN ? vals.length - STYLE_SHOWN : 0;
    if (extra) vals = vals.filter(([v], i) => i < STYLE_SHOWN || state.f.style.includes(v));
    html += `<details class="facet" data-facet="${k}" ${ui.closed.has(k) ? "" : "open"}><summary>${esc(title)}</summary>` +
      vals.map(([v, c]) => `<label class="${c ? "" : "zero"}"><input type="checkbox" data-f="${k}" value="${esc(v)}" ${state.f[k].includes(v) ? "checked" : ""}>` +
        `<span>${esc(v)}</span><small>${c}</small></label>`).join("") +
      (extra ? `<button class="more" data-more>Show ${extra} more</button>` : k === "style" && ui.allStyles ? `<button class="more" data-more>Show fewer</button>` : "") +
      `</details>`;
  }
  const guests = state.albums.filter((a) => a.visitor).length;
  if (guests) html += `<details class="facet" data-facet="guests" ${ui.closed.has("guests") ? "" : "open"}><summary>Guests</summary>` +
    `<label><input type="checkbox" data-guests ${state.visitors ? "checked" : ""}><span>Include guests' records</span><small>${guests}</small></label></details>`;
  $("#facets").innerHTML = html;
  const pills = FACETS.flatMap(([k, title]) => state.f[k].map((v) => `<button class="pill" data-unset="${k}" data-v="${esc(v)}">${esc(v)}</button>`));
  if (state.visitors) pills.push(`<button class="pill" data-unset="guests">Guests' records</button>`);
  $("#active").innerHTML = pills.join("") + (pills.length > 1 ? `<button class="clearall" data-clear>Clear all</button>` : "");
  $("#fcount").textContent = pills.length ? String(pills.length) : "";
  document.querySelectorAll(".sidehead [data-clear]").forEach((b) => { b.hidden = !pills.length; });
}

function render() {
  const q = norm(state.q.trim());
  let list = state.albums.filter((a) => passes(a));
  if (state.sort === "recent" && !q && !anyFilter()) list = state.provisional.concat(list);   // speed/genre unknown: unfiltered only
  const songs = [], score = new Map();
  if (q) list = list.filter((a) => { const v = textHit(a, q, songs); if (v) score.set(a, v); return v; });
  if (q) songs.sort((x, y) => y.s - x.s);
  const close = q && [...score.values()].some((v) => v === 1);
  const az = (x, y) => norm(x.artist).localeCompare(norm(y.artist)) || (x.year || "").localeCompare(y.year || "");
  const addedAt = (a) => Date.parse(a.added || "") || 0;
  const yr = (a) => parseInt(a.year, 10) || 0;
  const g = (a) => a.genre || NOGENRE;
  list.sort({
    recent: (x, y) => playedAt(y) - playedAt(x),
    added: (x, y) => addedAt(y) - addedAt(x) || az(x, y),
    year: (x, y) => (yr(y) - yr(x)) || az(x, y),
    "year-asc": (x, y) => ((yr(x) || 1e4) - (yr(y) || 1e4)) || az(x, y),
    plays: (x, y) => (y.plays || 0) - (x.plays || 0) || playedAt(y) - playedAt(x) || az(x, y),
    genre: (x, y) => (!x.genre) - (!y.genre) || g(x).localeCompare(g(y)) || az(x, y),
  }[state.sort] || az);
  if (q) list.sort((x, y) => (score.get(y) || 0) - (score.get(x) || 0));     // stable: keeps the chosen order within a score
  drawFacets(q);
  writeURL();

  // 45s hidden by the default speed filter: say how many (that also match the search) and offer to show them.
  const hidden45 = defaultSpeed() ? state.albums.filter((a) => rpmOf(a) === 45 && passes(a, "speed") && (!q || textHit(a, q))).length : 0;
  $("#count").innerHTML = (q
    ? `${songs.length} song${songs.length === 1 ? "" : "s"} · ${list.length} record${list.length === 1 ? "" : "s"} match “${esc(state.q.trim())}”${close ? " (incl. close matches)" : ""}`
    : `${list.length} record${list.length === 1 ? "" : "s"}`) +
    (hidden45 ? ` · <button class="show45" data-show45>show ${hidden45} 45${hidden45 === 1 ? "" : "s"}</button>` : "");
  $("#songs").hidden = !songs.length;
  $("#songs").innerHTML = songs.slice(0, 50).map(({ t, a }) =>
    `<li>♪ <b>${esc(t.title)}</b> <span>— ${esc(a.artist)}, <i>${esc(a.title)}</i>${badge(a) ? ` (${badge(a)})` : ""}</span></li>`).join("");
  const sub = (a) => a.provisional ? "▶ not in the catalog yet"
    : state.sort === "plays" ? `${a.plays || 0} side${a.plays === 1 ? "" : "s"} played`
    : state.sort === "added" && a.added ? "Added " + new Date(a.added).toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" })
    : a.year || "";
  const card = (a) => `
    <button class="rec" data-id="${esc(a.id)}">
      <div class="art">${art(a)}</div>
      <div class="meta"><div class="t">${esc(a.title)}${badge(a) ? `<span class="badge">${badge(a)}</span>` : ""}${a.visitor ? `<span class="badge">guest</span>` : ""}</div>
      <div class="a">${esc(a.artist)}</div><div class="y">${esc(sub(a))}</div></div>
    </button>`;
  let html = "", cur = null;
  for (const a of list) {
    if (state.sort === "genre" && g(a) !== cur) {
      cur = g(a);
      html += `<h3 class="ghead">${esc(cur)} <small>${list.filter((x) => g(x) === cur).length}</small></h3>`;
    }
    html += card(a);
  }
  $("#grid").innerHTML = html;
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
      ${a.genre ? `<div class="genre">${esc([a.genre, ...(a.genres || []).filter((g) => g !== a.genre)].join(" / "))}${a.styles?.length ? " · " + esc(a.styles.join(", ")) : ""}</div>` : ""}
      ${a.plays ? `<div class="y">Played ${a.plays} side${a.plays === 1 ? "" : "s"}</div>` : ""}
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
  const un = e.target.closest("[data-unset]");
  if (un) {
    if (un.dataset.unset === "guests") state.visitors = false;
    else state.f[un.dataset.unset] = state.f[un.dataset.unset].filter((v) => v !== un.dataset.v);
    return render();
  }
  if (e.target.closest("[data-clear]")) {
    for (const [k] of FACETS) state.f[k] = [];
    state.visitors = false;
    return render();
  }
  if (e.target.closest("[data-show45]")) { state.f.speed = []; return render(); }
  if (e.target.closest("[data-more]")) { ui.allStyles = !ui.allStyles; return render(); }
  if (e.target.closest("#fbtn")) return drawer(true);
  if (e.target.closest("#sideclose") || e.target === $("#scrim")) return drawer(false);
});
document.addEventListener("change", (e) => {
  const box = e.target.closest("[data-f]");
  if (box) {
    const k = box.dataset.f, v = box.value;
    state.f[k] = box.checked ? [...new Set([...state.f[k], v])] : state.f[k].filter((x) => x !== v);
    return render();
  }
  if (e.target.closest("[data-guests]")) { state.visitors = e.target.checked; return render(); }
  const ack = e.target.closest("[data-ack]");
  if (ack) { ack.checked ? ui.ack.add(ack.dataset.ack) : ui.ack.delete(ack.dataset.ack); return drawDialogButton(); }
  if (e.target.id === "sort") { state.sort = e.target.value; return render(); }
});
document.addEventListener("toggle", (e) => {          // remember which facet sections are collapsed
  const d = e.target.closest?.("details[data-facet]");
  if (d) d.open ? ui.closed.delete(d.dataset.facet) : ui.closed.add(d.dataset.facet);
}, true);
function drawer(open) {
  $("#side").classList.toggle("open", open);
  $("#scrim").hidden = !open;
  $("#fbtn").setAttribute("aria-expanded", open);
}
document.addEventListener("keydown", (e) => { if (e.key === "Escape" && $("#side").classList.contains("open")) drawer(false); });
window.addEventListener("popstate", () => { readURL(); syncSort(); render(); });
$("#sort").innerHTML = SORTS.map(([k, l]) => `<option value="${k}">${esc(l)}</option>`).join("");
const syncSort = () => { $("#sort").value = state.sort; };
$("#q").addEventListener("input", (e) => { state.q = e.target.value; render(); });

fetch("catalog.json", { cache: "no-cache" })
  .then((r) => r.json())
  .then((cat) => {
    state.albums = cat.albums;
    readURL();                                            // facets/sort/search from the ?query
    syncSort();
    if (typeof loadRecent === "function") { loadPlays(); loadRecent(); }
    $("#foot").innerHTML = `Updated ${esc(cat.generated)} · ♪ = heard on the turntable · <a href="catalog.json" style="color:inherit">catalog.json</a> · <a href="https://db-ip.com" style="color:inherit">IP Geolocation by DB-IP</a>`;
    render();
  })
  .catch(() => { $("#count").textContent = "Couldn't load the catalog."; });

// ---------- Live: now playing, player, listening-party requests ----------
// State comes from Needlestack's public component over SSE: the whole live state as a "now" event on every connection
// and on every change, "ping" every 15 s. Requests and votes go to the same /api (forwarded to the turntable).
const BASE = "https://chombo.tail051b6f.ts.net";
// Served by the public component itself (stream.coldvoid.org, behind Fastly): the live API and the RSS are same-origin.
const HERE = location.hostname === "stream.coldvoid.org" ? "" : BASE;
const STREAM = BASE + "/live.mp3", API = HERE + "/api";
// HLS: the same MP3 cut into 4 s segments (chombo /hls), served through Fastly. The default; ?hls=0 switches this
// browser to the direct MP3 stream (sticky), ?hls=1 back.
const HLS_URL = "https://stream.coldvoid.org/hls/live.m3u8", HLS_JS = "hls.light.min.js?v=1.7.5";   // Fastly → chombo /hls
const HLS_DEFAULT = true;
// Listening heartbeat -> chombo vinyl-presence (join pushes, listener count + log across HLS and MP3). One random id
// per listen (no cookies); MP3 also carries it on /live.mp3 so the relay and the heartbeat count as one listener.
// chombo presence (join pushes, HLS log) + the public component (/now places)
const PRESENCE = [BASE + "/presence", API + "/presence"], HB_MS = 20000;
let listenSid = null, beatStarted = false;
const newSid = () => (crypto.randomUUID ? crypto.randomUUID() : (Math.random().toString(36).slice(2) + Date.now().toString(36)).padEnd(12, "0"));
function beat(ev) {
  if (!listenSid) return;
  try { const b = JSON.stringify({ sid: listenSid, ev, t: transport }); PRESENCE.forEach((u) => navigator.sendBeacon(u, b)); } catch { /* never break playback */ }
}
const hlsWanted = (() => {
  try {
    const q = new URLSearchParams(location.search).get("hls");
    if (q === "1" || q === "0") localStorage.vinylHls = q;
    return (localStorage.vinylHls ?? (HLS_DEFAULT ? "1" : "0")) === "1";
  } catch { return HLS_DEFAULT; }
})();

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
  try { const v = JSON.parse(localStorage.vinylVoted || "{}"); return (v.p === live?.party_id && v.ids) || []; } catch { return []; }
}
const hasVoted = (id) => votedSet().includes(id);
function markVoted(id) {
  const ids = votedSet();
  if (!ids.includes(id)) ids.push(id);
  localStorage.vinylVoted = JSON.stringify({ p: live?.party_id, ids });
}

// Player. `playing` = the listener wants audio. If the stream drops (error, server closed it, or silent stall),
// reconnect with backoff (~1, 2, 4, 8, then 15 s, jittered) at the live point; give up after GIVE_UP_MS.
// There is no rewind: every start or reconnect joins at the live point, and a pause is a stop.
const GIVE_UP_MS = 60000, STALL_MS = 8000;
const rc = { timer: null, attempt: 0, since: 0 };       // reconnect state
let reconnecting = false, lastTime = 0, lastAdvance = 0;
let resumeUntil = 0;   // after giving up, live-feed (SSE) recovery may resume playback until this time
const RESUME_WINDOW_MS = 5 * 60000;

// Transport. HLS goes native where Safari supports it (keeps iOS lock-screen/background playback), else hls.js
// (Chrome/Firefox/Edge, via MSE). Two HLS failures in a row before audio plays = MP3 for the rest of that listen.
let transport = "mp3";          // what the current attempt uses: "hls" | "mp3"
let hlsFails = 0;
let hls = null;                 // hls.js instance while attached
const nativeHls = () => /Apple/.test(navigator.vendor || "") && audio.canPlayType("application/vnd.apple.mpegurl") !== "";
let hlsLoading = null;
function loadHls() {            // fetch hls.js once; resolves to window.Hls (or rejects)
  return hlsLoading || (hlsLoading = new Promise((ok, fail) => {
    const sc = document.createElement("script");
    sc.src = HLS_JS; sc.async = true;
    sc.onload = () => (window.Hls ? ok(window.Hls) : fail(new Error("no Hls")));
    sc.onerror = () => { hlsLoading = null; fail(new Error("hls.js failed to load")); };
    document.head.appendChild(sc);
  }));
}
// Preload hls.js while idle so ▶ can start it synchronously (play() must run inside the tap for autoplay rules).
if (hlsWanted && !nativeHls()) (window.requestIdleCallback || setTimeout)(() => loadHls().catch(() => {}));

function detach() {             // stop downloading and release the decoder
  if (hls) { hls.destroy(); hls = null; }
  audio.pause(); audio.removeAttribute("src"); audio.load();
}

function startStream() {
  detach();
  lastTime = 0; lastAdvance = Date.now();
  transport = hlsWanted && hlsFails < 2 ? "hls" : "mp3";
  const mp3 = () => STREAM + "?t=" + Date.now() + (listenSid ? "&sid=" + listenSid : "");   // fresh URL = live point
  if (transport === "mp3") audio.src = mp3();
  else if (nativeHls()) audio.src = HLS_URL;                           // Safari starts at the live edge
  else if (window.Hls && window.Hls.isSupported()) {
    const Hls = window.Hls;
    hls = new Hls({
      liveSyncDurationCount: 3,          // start ~3 segments (12 s) behind the live edge
      liveMaxLatencyDurationCount: 5,    // drifted further behind (stall) -> jump back to live
      maxBufferLength: 12, backBufferLength: 4,
    });
    const mine = hls;
    hls.on(Hls.Events.ERROR, (_, d) => { if (d.fatal && hls === mine) streamTrouble(); });
    hls.loadSource(HLS_URL);
    hls.attachMedia(audio);
  } else {                                // hls.js not loaded (yet / failed) or no MSE: MP3 this time
    if (window.Hls) hlsFails = 2;         // loaded but unsupported: don't keep trying
    else loadHls().catch(() => {});
    transport = "mp3";
    audio.src = mp3();
  }
  audio.play().catch((e) => {
    if (e && e.name === "NotAllowedError") { stopStream(); toast("Tap ▶ to resume."); }   // needs a fresh gesture
    else if (e && e.name === "AbortError") { /* superseded by a newer attempt */ }
    else streamTrouble();
  });
}
function stopStream() {
  if (beatStarted) beat("stop");
  beatStarted = false; listenSid = null;
  playing = reconnecting = false;
  clearTimeout(rc.timer); rc.timer = null; rc.attempt = 0;
  detach();
  drawNow();
}
function setPlaying(on) {
  resumeUntil = 0;                                        // an explicit ▶/■ overrides any pending auto-resume
  if (!on) return stopStream();
  playing = true; reconnecting = false; rc.attempt = 0; hlsFails = 0;
  listenSid = listenSid || newSid();
  startStream();
  drawNow();
}
function streamTrouble() {
  if (!playing || rc.timer) return;                       // not ours to fix / retry already scheduled
  if (transport === "hls") hlsFails++;
  if (!reconnecting) { reconnecting = true; rc.since = Date.now(); drawNow(); }
  if (Date.now() - rc.since > GIVE_UP_MS) {
    stopStream();
    resumeUntil = Date.now() + RESUME_WINDOW_MS;
    toast("Lost the stream. It'll resume when the connection's back, or press ▶.");
    return;
  }
  const delay = Math.min(1000 * 2 ** rc.attempt, 15000) * (0.8 + Math.random() * 0.4);
  rc.attempt++;
  detach();
  rc.timer = setTimeout(() => { rc.timer = null; if (playing) startStream(); }, delay);
}
audio.addEventListener("error", streamTrouble);
audio.addEventListener("ended", streamTrouble);            // a live stream only "ends" when the connection closed
audio.addEventListener("playing", () => {
  hlsFails = 0;
  if (!beatStarted && listenSid) { beatStarted = true; beat("start"); }
  if (reconnecting) { reconnecting = false; rc.attempt = 0; drawNow(); }
  lastAdvance = Date.now();
});
// Paused from outside the page (lock screen, headphones, OS media keys): treat it as ■, so the next ▶ joins live
// instead of resuming a stale buffer. Our own detach() leaves `playing` false, `reconnecting` true, or a new
// attempt already playing by the time this (asynchronous) event arrives.
audio.addEventListener("pause", () => { if (playing && !reconnecting && audio.paused) stopStream(); });
if ("mediaSession" in navigator) {
  const ms = navigator.mediaSession, set = (a, f) => { try { ms.setActionHandler(a, f); } catch { /* unsupported */ } };
  set("play", () => setPlaying(true));
  set("pause", () => setPlaying(false));
  set("stop", () => setPlaying(false));
  for (const a of ["seekbackward", "seekforward", "seekto", "previoustrack", "nexttrack"]) set(a, null);
}
// The live feed (SSE) and the stream share one path (Funnel → chombo): when the feed comes back,
// the stream very likely can too. Called on every SSE "state" (connect); a no-op unless we're in trouble.
function sseRecovered() {
  if (playing && reconnecting) {                          // retrying: try now instead of waiting out the backoff
    clearTimeout(rc.timer); rc.timer = null; rc.attempt = 0;
    startStream();
  } else if (!playing && Date.now() < resumeUntil) {      // gave up recently: pick up where the listener left off
    resumeUntil = 0; playing = true; reconnecting = true; rc.since = Date.now(); rc.attempt = 0; hlsFails = 0;
    listenSid = newSid();
    startStream(); drawNow();
  }
}

setInterval(() => { if (playing && beatStarted) beat("hb"); }, HB_MS);
addEventListener("pagehide", () => { if (playing && beatStarted) beat("stop"); });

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

async function send(kind, id) {
  const a = state.albums.find((x) => x.id === id) || {};
  const url = kind === "vote" ? `${API}/requests/${id}/vote` : `${API}/requests`;
  const body = kind === "vote" ? undefined : JSON.stringify({ record_id: id, artist: a.artist || "", title: a.title || id });
  try {
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json", "X-Listener": voter }, body });
    const j = await r.json().catch(() => ({}));
    if (r.ok) {
      markVoted(id);
      const n = j.votes || 1, t = j.title || a.title || "it";
      toast(kind === "vote" || n > 1 ? `▲ Upvoted: ${t} (${n} vote${n === 1 ? "" : "s"})` : `🙋 Requested: ${t}`);
    } else toast(j.error || "That didn't work. Try again in a moment.");
  } catch { toast("Couldn't reach the turntable."); }
  drawNow(); drawDialogButton();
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

// Small "stream URL" button on the card, for VLC / internet-radio apps that want a plain Icecast (MP3) stream.
const ICE_SVG = '<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true" fill="none" stroke="currentColor" ' +
  'stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="1.6" fill="currentColor"/>' +
  '<path d="M8.5 8.5a5 5 0 0 0 0 7M15.5 8.5a5 5 0 0 1 0 7M5.6 5.6a9 9 0 0 0 0 12.8M18.4 5.6a9 9 0 0 1 0 12.8"/></svg>';
async function copyStreamUrl(e) {
  e.preventDefault();
  try {
    await navigator.clipboard.writeText(STREAM);
    toast("Stream URL copied: paste it into VLC or any internet-radio app.");
  } catch {
    window.open(STREAM, "_blank", "noopener");             // no clipboard: open the stream itself
  }
}

function drawNow() {
  const box = $("#now"), n = live;
  const party = !!(n && n.party), on = !!(n && n.live);
  const dot = $("#livedot");
  if (dot) { dot.classList.toggle("on", on); dot.title = on ? "Live now" : "Not live right now"; }
  if (!playing && !on && !party) { box.hidden = true; return; }
  const p = on && n.playing && !/^unknown/i.test(n.playing.title || "") ? n.playing : null;
  let line = on ? "Live from the turntable" : "Between records", from = "", cover = "";
  if (p) {
    line = `${p.artist} – ${p.title}`;
    const a = state.albums.find((x) => norm(x.title) === norm(p.album) && norm(x.artist).includes(norm(p.artist).split(" ")[0]));
    if (p.album) from = `from <i>${esc(p.album)}</i>`;
    cover = (a && a.cover) || p.image || "";
  }
  const item = (r) => {
    const a = state.albums.find((x) => x.id === r.id), v = hasVoted(r.id);
    return `<li><button class="rq" data-open="${esc(r.id)}">${a && a.cover ? `<img src="${esc(a.cover)}" alt="">` : "<span>💿</span>"}
        <span><b>${esc(r.title)}</b><br><small>${esc(r.artist)}</small></span></button>
      <button class="up" data-up="${esc(r.id)}" aria-pressed="${v}" ${v ? "disabled" : ""} aria-label="Upvote ${esc(r.title)}">▲ ${r.votes}</button></li>`;
  };
  // Requests split by format: LPs vs singles (7" / 12"), each in vote order as the turntable sent them.
  const single = (r) => isSingle(state.albums.find((x) => x.id === r.id));
  const groups = party ? [["LPs", n.requests.filter((r) => !single(r))], ["Singles", n.requests.filter(single)]].filter(([, xs]) => xs.length) : [];
  const reqs = groups.map(([name, xs]) => (groups.length > 1 ? `<div class="rsub">${name}</div>` : "") + `<ol>${xs.map(item).join("")}</ol>`).join("");
  box.innerHTML = `<div class="nowtop">
      <button class="play" type="button" aria-label="${playing ? "Stop" : "Listen live"}">${playing ? "■" : "▶"}</button>
      ${cover ? `<img src="${esc(cover)}" alt="">` : '<span style="font-size:2rem">📀</span>'}
      <div><div class="live">${on ? `<span class="dot on"></span> ON THE TURNTABLE NOW` : "🎉 LISTENING PARTY"}${listenersText(n)}</div><div class="np">${esc(line)}</div>
      <div class="from">${from ? from + " · " : ""}${playing ? (reconnecting ? "reconnecting…" : "listening" + (hlsWanted ? ` (${transport === "hls" ? "HLS" : "MP3"})` : "")) : "press ▶ to listen"}</div></div>
      <a class="ice" href="${STREAM}" title="Icecast (MP3) stream for VLC and other players: click to copy the URL"
         aria-label="Copy the Icecast MP3 stream URL">${ICE_SVG}</a></div>
    ${deckLine(n)}
    ${party ? `<details class="reqs"${reqsOpen() ? " open" : ""}><summary class="rh">${reqsSummary(n.requests)}</summary>
      ${groups.length === 1 ? `<div class="rsub">${groups[0][0]}</div>` : ""}
      ${reqs || `<p class="from">No requests yet. Tap any record below to request it.</p>`}</details>` : ""}`;
  const det = box.querySelector("details.reqs");
  if (det) det.addEventListener("toggle", () => { try { localStorage.vinylReqsOpen = det.open ? "1" : ""; } catch {} });
  box.querySelector(".play").onclick = () => setPlaying(!playing);
  box.querySelector(".ice").onclick = copyStreamUrl;
  box.hidden = false;
}

// On deck: the host said they're putting this request on next. Shown above the (folded) requests.
function deckLine(n) {
  const d = n && n.on_deck;
  if (!d) return "";
  const a = state.albums.find((x) => x.id === d.id), cover = (a && a.cover) || d.cover;
  return `<div class="deck"><button class="rq" data-open="${esc(d.id)}">${cover ? `<img src="${esc(cover)}" alt="">` : "<span>💿</span>"}
      <span><small>ON DECK</small><br><b>${esc(d.title)}</b>${d.artist ? ` <small>· ${esc(d.artist)}</small>` : ""}</span></button></div>`;
}

// Requests are folded by default; the summary says how many records, how many requests (votes), and how many are yours.
const reqsOpen = () => { try { return localStorage.vinylReqsOpen === "1"; } catch { return false; } };
function reqsSummary(rs) {
  if (!rs.length) return "Requests · none yet";
  const votes = rs.reduce((t, r) => t + (r.votes || 0), 0), mine = rs.filter((r) => hasVoted(r.id)).length;
  const pl = (k, w) => `${k} ${w}${k === 1 ? "" : "s"}`;
  return `Requests · ${pl(rs.length, "record")} · ${pl(votes, "request")}${mine ? ` · ${mine} yours` : ""}`;
}

// The catalog record on the turntable now (matched from now-playing's album + artist), or null.
function nowRecord() {
  const p = live && live.live && live.playing;
  if (!p || !p.album) return null;
  return state.albums.find((x) => norm(x.title) === norm(p.album) && norm(x.artist).includes(norm(p.artist).split(" ")[0])) || null;
}
const isSingle = (a) => a && a.kind !== "LP";
// The "Request" button inside an open record dialog follows live state too.
function drawDialogButton() {
  const slot = $("#dlg .reqslot");
  if (!slot) return;
  const id = slot.dataset.id;
  if (!live || !live.party || state.albums.find((x) => x.id === id)?.visitor) { slot.innerHTML = ""; return; }
  if (live.on_deck && live.on_deck.id === id) { slot.innerHTML = `<button class="reqbtn" disabled>⏭ On deck: going on next</button>`; return; }
  const r = live.requests.find((x) => x.id === id), v = hasVoted(id);
  // An LP (33⅓) is playing and this is a 45: confirm first (the speed has to change mid-party).
  const tgt = state.albums.find((x) => x.id === id), cur = nowRecord();
  const warn = !v && tgt && cur && cur.id !== id && rpmOf(cur) === 33 && rpmOf(tgt) === 45;
  const ok = !warn || ui.ack.has(id);
  slot.innerHTML = (warn ? `<label class="speedwarn"><input type="checkbox" data-ack="${esc(id)}" ${ui.ack.has(id) ? "checked" : ""}>
      <span>An LP is playing at 33⅓ (<i>${esc(cur.title)}</i>). This is a 45, so the speed will need to change. Request it anyway?</span></label>` : "") +
    `<button class="reqbtn" data-req="${esc(id)}" ${v || !ok ? "disabled" : ""}>${
    v ? (r ? `✓ You're in (${r.votes} vote${r.votes === 1 ? "" : "s"})` : "✓ Requested") :
    r ? `▲ Upvote this request (${r.votes})` : "🙋 Request this record"}</button>`;
}


// We own reconnection instead of trusting EventSource's built-in retry: browsers differ, and Chrome was seen
// going silent (no error, no open) on a retry after an outage. Every error — including the server's planned
// ~60 s cycle end — closes the source and reconnects with backoff (~1 s doubling to 30 s, jittered);
// an attempt that hasn't delivered "now" within 10 s is treated as stuck.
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
  es.addEventListener("now", (e) => { live = JSON.parse(e.data); seen(); trackChanged(); drawNow(); drawDialogButton(); drawListenersDialog(); sseRecovered(); });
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
  if (up) return send("vote", up.dataset.up);
  const req = e.target.closest("[data-req]");
  if (req) return send(live?.requests?.some((r) => r.id === req.dataset.req) ? "vote" : "request", req.dataset.req);
  const o = e.target.closest("[data-open]");
  if (o) return open(o.dataset.open);
});
connect();

// ---------- Recently played: composed from the turntable's RSS feed ----------
// Each <item> names its catalog record in <vinyl:record>. Re-read on load, a few seconds after every new
// track (vinyl-id logs the play before it announces it), and every 5 min. Last-Modified makes re-reads cheap.
const RECENT = HERE + "/recent.rss", RSS_NS = "https://se7enmilgram.github.io/vinyl/#rss";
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
    if ((state.sort === "recent" || state.sort === "plays") && state.albums.length) render();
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
      if (x.plays != null) a.plays = x.plays;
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
