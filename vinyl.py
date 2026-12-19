#!/usr/bin/env python3
"""vinyl — catalog records by playing them.

FivePis (vinyl-id.service) logs Shazam matches and silence events to events.jsonl.
This tool pulls that log, splits it into sides, resolves each side to an album (or a
45) via MusicBrainz, auto-confirms the obvious ones, and publishes confirmed records
to docs/catalog.json for the static GitHub Pages site.

Album-level only: we care which songs are on the shelf, not which pressing.
"""
import argparse, datetime as dt, difflib, hashlib, json, os, re, sqlite3, subprocess, sys, time, unicodedata
import urllib.error, urllib.parse, urllib.request
import genres                      # main genre per record (Discogs list) + styles
import lookup                      # staged MusicBrainz -> Discogs -> Apple -> Wikipedia lookup + the phone question
from pathlib import Path

REPO = Path(__file__).resolve().parent
DOCS = REPO / "docs"
DB = Path(os.environ.get("VINYL_DB", Path.home() / ".local/share/vinyl/vinyl.db"))
PULL = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-T", "fivepis-events"]
MB = "https://musicbrainz.org/ws/2"
UA = "vinyl-catalog/0.1 ( https://github.com/se7enmilgram/vinyl )"
SESSION_BREAK = 12 * 60      # no events this long = new side, even without a side_over (seed data)
FLIP_WINDOW = 10 * 60        # a 45's B-side within this of its A-side = same record
AUTO_MIN_TRACKS = 4          # distinct album tracks in one session = confirmed, if side layout is unknown
HANDFUL = 3                  # "a handful": this many songs in tracklist order + Shazam's album agreeing = committed
AUTO_COMMITTED = []          # (key, record) auto-confirmed by the last build(): sync announces them (Undo / Guest)
from zoneinfo import ZoneInfo
TZ = ZoneInfo("America/Denver")          # was a fixed -06:00, which is wrong half the year
FORTYFIVE = os.environ.get("VINYL_45S", "http://127.0.0.1:8097/accepted.json")   # label-photo intake app
FORTYFIVE_SHELF = "45s crate"


# ---------- text matching ----------

def norm(s, keep_paren=False):
    """Loose title/artist key: no accents, no (feat. …)/[Remastered]/(Bonus Track), no punctuation."""
    s = re.sub(r"[\u2010-\u2015\u2212]", " ", s or "")            # en/em dashes: "1967–1970"
    s = re.sub(r"['\u2018\u2019`]", "", s)                        # apostrophes: Don’t = Don't = Dont
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    if not keep_paren:
        s = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", s)
    s = re.sub(r"\s+-\s+.*\b(remaster\w*|version|edit|mono|stereo|live|mix)\b.*$", "", s)
    s = s.replace("&", " and ")
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def same(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return False
    if re.findall(r"\d+", a) != re.findall(r"\d+", b):   # "Teenage Lightning 1" vs "… 2"
        return False
    if a == b or (min(len(a), len(b)) >= 6 and (a in b or b in a)):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.88


def main_artist(s):
    return re.split(r"\s+(?:&|and|feat\.?|ft\.?|featuring|x|with)\s+|,\s*", s or "", flags=re.I)[0].strip()


def credit_of(rg):
    """MusicBrainz artist credit -> the name on the record ("Kool" + " & " + "The Gang"); "" without one."""
    return "".join(x.get("name", "") + x.get("joinphrase", "") for x in (rg or {}).get("artist-credit") or []).strip()


def ts(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%S%z")


# ---------- storage ----------

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, ts TEXT, kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS mb_cache (url TEXT PRIMARY KEY, body TEXT, fetched TEXT);
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY,
    key TEXT UNIQUE,             -- rg:<mbid> / single:<…> / unresolved:<…>
    kind TEXT,                   -- LP | 7" | 12"  (size; the page shows speed, see rpm)
    artist TEXT, title TEXT, year TEXT,
    rgid TEXT, release_id TEXT,
    status TEXT DEFAULT 'pending',   -- pending | confirmed | rejected
    confirmed_by TEXT,           -- auto | manual
    reason TEXT,                 -- why auto-confirm fired (or why not)
    tracks TEXT DEFAULT '[]',    -- [{"n": "A1", "title": …}]
    heard TEXT DEFAULT '[]',     -- titles as Shazam reported them
    first_heard TEXT, last_played TEXT,
    manual INTEGER DEFAULT 0     -- added with `vinyl add`; never rebuilt from events
);
"""


def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=300)   # a sync can hold the write lock ~30 s (MusicBrainz); backups read it
    c.row_factory = sqlite3.Row
    c.executescript(SCHEMA)
    cols = {r[1] for r in c.execute("PRAGMA table_info(records)")}
    if "shelf" not in cols:              # where the record lives: shelf name + left-to-right position
        c.execute("ALTER TABLE records ADD COLUMN shelf TEXT")
        c.execute("ALTER TABLE records ADD COLUMN shelf_pos REAL")
    if "rpm" not in cols:                # playing speed override (33 | 45); NULL = from kind, see RPM_BY_KIND
        c.execute("ALTER TABLE records ADD COLUMN rpm INTEGER")
    if "added" not in cols:              # when it joined the catalog (first published); ISO with offset
        c.execute("ALTER TABLE records ADD COLUMN added TEXT")
    if "visitor" not in cols:            # 1 = a guest brought it to play; we don't own it (hidden on the page)
        c.execute("ALTER TABLE records ADD COLUMN visitor INTEGER NOT NULL DEFAULT 0")
    if "plays" not in cols:              # sides played (recomputed by build() from all events)
        c.execute("ALTER TABLE records ADD COLUMN plays INTEGER NOT NULL DEFAULT 0")
    if "genre" not in cols:              # main genre (Discogs top-level list) + all genres/styles; see genres.py
        c.execute("ALTER TABLE records ADD COLUMN genre TEXT")
        c.execute("ALTER TABLE records ADD COLUMN genres TEXT")         # JSON list, main first
        c.execute("ALTER TABLE records ADD COLUMN styles TEXT")         # JSON list (Discogs styles)
        c.execute("ALTER TABLE records ADD COLUMN genre_src TEXT")      # discogs | discogs-master | … | manual
        c.execute("ALTER TABLE records ADD COLUMN genre_checked TEXT")  # last lookup (also when nothing found)
    return c


RPM_BY_KIND = {"LP": 33, '7"': 45, '12"': 45}   # 12" singles are usually 45; override with `vinyl rpm ID 33`


def rpm_of(r):
    return r["rpm"] or RPM_BY_KIND.get(r["kind"], 33)


# ---------- MusicBrainz (1 req/s, cached forever) ----------

_last = [0.0]
MB_GAP = [1.1]                 # seconds between UNCACHED MusicBrainz requests (backfills raise it)


class MBError(Exception):
    pass


def mb(c, path, **params):
    url = f"{MB}/{path}?" + urllib.parse.urlencode({**params, "fmt": "json"})
    row = c.execute("SELECT body FROM mb_cache WHERE url=?", (url,)).fetchone()
    if row:
        return json.loads(row["body"])
    for attempt in range(4):
        time.sleep(max(0, MB_GAP[0] - (time.time() - _last[0])))
        _last[0] = time.time()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode()
            c.execute("INSERT OR REPLACE INTO mb_cache VALUES (?,?,?)", (url, body, dt.datetime.now(TZ).isoformat()))
            c.commit()
            return json.loads(body)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503):
                raise MBError(f"{e.code} {url}")
        except (urllib.error.URLError, TimeoutError) as e:
            err = e
        time.sleep(2 * (attempt + 1))
    raise MBError(f"MusicBrainz unavailable: {url}")


def q(s):
    return '"' + re.sub(r'["\\]', " ", s) + '"'


def recordings(c, artist, title):
    """MB recordings matching artist+title -> [(release_group, release)]."""
    a = main_artist(artist)
    t = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", title).strip() or title
    res = mb(c, "recording", query=f"recording:{q(t)} AND artist:{q(a)}", limit=25)
    out = []
    for rec in res.get("recordings", []):
        credit = " ".join(x.get("name", "") for x in rec.get("artist-credit", []))
        if rec.get("score", 0) < 80 or not same(rec.get("title"), title) or not same(main_artist(credit), a):
            continue
        for rel in rec.get("releases", []):
            if rel.get("release-group"):
                out.append((rel["release-group"], rel))
    return out


def mb_len(t):
    """Track length from a MusicBrainz track (ms) -> {"len": seconds, "len_src": "musicbrainz"}, or {} when unknown.
    Lengths are HINTS for vinyl-id (first-play boundary prediction); boundaries measured on your vinyl win."""
    ms = t.get("length") or (t.get("recording") or {}).get("length")
    return {"len": round(ms / 1000, 1), "len_src": "musicbrainz"} if ms else {}


def add_lengths(tracks, found):
    """Copy len/len_src from `found` onto `tracks` (by position when the lists line up, else by title).
    Never overwrites a length already stored. Returns the number of tracks that gained one."""
    n = 0
    aligned = len(found) == len(tracks) and all(same(a["title"], b["title"]) for a, b in zip(tracks, found))
    for i, t in enumerate(tracks):
        if t.get("len"):
            continue
        f = found[i] if aligned else next((x for x in found if same(x["title"], t["title"])), None)
        if f and f.get("len"):
            t["len"], t["len_src"] = f["len"], f.get("len_src")
            n += 1
    return n


def best_release(c, rgid, heard):
    """Pick the release whose tracklist best represents the album on vinyl: covers what was heard,
    then the most common vinyl track count (the canonical LP, not a bonus-track reissue or one disc of two),
    then the earliest."""
    res = mb(c, "release", **{"release-group": rgid, "inc": "media recordings", "limit": 100})
    cands = []
    for rel in res.get("releases", []):
        tracks = [{"n": norm_pos(t.get("number") or str(t.get("position"))), "title": t.get("title"), **mb_len(t)}
                  for m in rel.get("media", []) for t in m.get("tracks", [])]
        vinyl = any("vinyl" in (m.get("format") or "").lower() or '"' in (m.get("format") or "")
                    for m in rel.get("media", []))
        if tracks:
            cands.append((rel, tracks, vinyl))
    if not cands:
        return None
    pool = [x for x in cands if x[2]] or cands
    common = {}
    for _, tracks, _ in pool:
        common[len(tracks)] = common.get(len(tracks), 0) + 1

    def score(x):
        rel, tracks, vinyl = x
        cover = sum(any(same(h, t["title"]) for t in tracks) for h in heard)
        year = int((rel.get("date") or "9999")[:4] or 9999)
        return (cover, seq_fit(tracks, heard), vinyl, common.get(len(tracks), 0), -year)

    rel, tracks, vinyl = max(cands, key=score)
    years = [r.get("date", "")[:4] for r in res.get("releases", []) if r.get("date")]
    return {"release_id": rel["id"], "tracks": tracks, "vinyl": vinyl, "year": min(years) if years else None}


def resolve_album(c, artist, tracks, shazam_album):
    """Release group that contains the most of these songs (studio album preferred)."""
    tally = {}
    for t in tracks:
        seen = set()
        for rg, rel in recordings(c, artist, t["title"]):
            if rg["id"] in seen:
                continue
            seen.add(rg["id"])
            e = tally.setdefault(rg["id"], {"rg": rg, "hits": 0})
            e["hits"] += 1
    if not tally:
        return None

    def score(e):
        rg = e["rg"]
        studio = rg.get("primary-type") == "Album" and not rg.get("secondary-types")
        return (e["hits"], studio, difflib.SequenceMatcher(None, norm(rg.get("title")), norm(shazam_album)).ratio())

    best = max(tally.values(), key=score)
    if best["hits"] < min(2, len(tracks)):
        return None
    return best["rg"]


def _single_has(c, rgid, titles):
    """Does a release of this release group carry every one of `titles`? (One release fetch, cached.)"""
    res = mb(c, "release", **{"release-group": rgid, "inc": "recordings", "limit": 5})
    for rel in res.get("releases", []):
        names = [t.get("title") for m in rel.get("media", []) for t in m.get("tracks", [])]
        if all(any(same(n, t) for n in names) for t in titles):
            return True
    return False


def resolve_single(c, artist, titles):
    """Release group of type Single/EP containing all given songs (A and B side when both heard).

    1. songs search: singles every heard song appears on; 2. (2026-12-13) singles search by the first title,
    verified against a release's track list - the songs search lists only some releases of each recording, so it
    misses singles (George Benson, Lady Love Me (One More Time) / In Search of a Dream). A lone side (one title) only
    resolves to a single NAMED after it: a song that is some other single's B-side is not that record."""
    groups = None
    for t in titles:
        rgs = {rg["id"]: rg for rg, _ in recordings(c, artist, t)
               if rg.get("primary-type") in ("Single", "EP")}
        groups = rgs if groups is None else {k: v for k, v in groups.items() if k in rgs}
    named = lambda rg: any(same(part.strip(), titles[0]) for part in re.split(r"\s+/\s+", rg.get("title") or ""))
    for rg in (groups or {}).values():
        if len(titles) > 1 or named(rg):
            return rg
    a = main_artist(artist)
    t0 = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", titles[0]).strip() or titles[0]
    res = mb(c, "release-group", query=f"releasegroup:{q(t0)} AND artist:{q(a)} AND (primarytype:single OR primarytype:ep)",
             limit=10)
    for rg in res.get("release-groups", []):
        credit = " ".join(x.get("name", "") for x in rg.get("artist-credit", []))
        if rg.get("score", 0) < 80 or not same(main_artist(credit), a) or not named(rg):
            continue
        if len(titles) == 1 or _single_has(c, rg["id"], titles):
            return rg
    return None

# ---------- events -> sides -> records ----------

def pull(c):
    out = subprocess.run(PULL, capture_output=True, text=True, timeout=60)
    if out.returncode:
        sys.exit(f"pull from FivePis failed: {out.stderr.strip()}")
    new = 0
    for line in out.stdout.splitlines():
        if not line.strip():
            continue
        d = json.loads(line)
        cur = c.execute("INSERT OR IGNORE INTO events VALUES (?,?,?,?)",
                        (hashlib.sha1(line.encode()).hexdigest(), d["ts"], d["kind"], line))
        new += cur.rowcount
    c.commit()
    return new


MAX_45_SIDE = 8 * 60         # a 7" side runs at most this long (12" singles are asked, not auto-filed)
END_GAPS = 45                # gaps this close to side_over are the side ending, not a gap between tracks


def sides(c):
    """Group match events into listening sides: split on side_over or long quiet. Each match event gets "_side":
    {"secs": first event -> side end, "gaps": silences BETWEEN tracks} - a single's side has none."""
    evs = sorted((json.loads(r["data"]) for r in c.execute("SELECT data FROM events")), key=lambda e: ts(e["ts"]))
    out, cur, last = [], [], None
    win = []                                     # every event of the current side window (gaps too)

    def close(end, take_s=None):
        if cur:
            t0 = ts(win[0]["ts"]) if win else ts(cur[0]["ts"])
            gaps = sum(1 for e in win if e["kind"] == "gap" and (end - ts(e["ts"])).total_seconds() > END_GAPS)
            for e in cur:
                e["_side"] = {"secs": (end - t0).total_seconds(), "gaps": gaps, "take_s": take_s}
            out.append(list(cur))

    for e in evs:
        t = ts(e["ts"])
        if cur and last and (t - last).total_seconds() > SESSION_BREAK:
            close(last); cur.clear(); win.clear()
        if e["kind"] == "side_over":
            close(t, e.get("take_s")); cur.clear(); win.clear()
            last = t
            continue
        win.append(e)
        if e["kind"] == "match" and not any(same(x["title"], e["title"]) and same(x["artist"], e["artist"]) for x in cur):
            cur.append(e)
        last = t
    if cur:
        close(last)
    return out


def discogs_cover(key, dg):
    """A Discogs record's cover, fetched once into the local covers (the catalog page's cover() finds it there)."""
    path = local_cover(key)
    if path.exists() or not dg.get("cover_url") or not lookup.DISCOGS_TOKEN:
        return
    try:
        req = urllib.request.Request(dg["cover_url"], headers={"User-Agent": UA, "Authorization": f"Discogs token={lookup.DISCOGS_TOKEN}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            data = r.read()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    except Exception as e:
        print(f"  ! cover for {key}: {e}", file=sys.stderr)


def single_side(e):
    """Does this side look like one side of a single? Needs the side length MEASURED by the identifier (side_over
    "take_s", 2026-12-13): the event window alone can't tell a 45 from an LP side where one song was recognised
    (continuous ambient / dub sides have no gaps and one late match). Older sides without it never qualify."""
    sd = e.get("_side") or {}
    return sd.get("take_s") is not None and sd["take_s"] <= MAX_45_SIDE and sd.get("gaps", 99) == 0

def groups(c):
    """Each side split by artist -> [(artist, [match events])] in time order."""
    out = []
    for side in sides(c):
        by = {}
        for e in side:
            by.setdefault(norm(main_artist(e["artist"])), []).append(e)
        out += [(v[0]["artist"], v) for v in by.values()]
    return sorted(out, key=lambda g: ts(g[1][0]["ts"]))


def positions(tracks, heard):
    """Tracklist index of each heard song in play order (None = not on this release)."""
    return [next((i for i, t in enumerate(tracks) if same(h, t["title"])), None) for h in heard]


def side_of(t):
    m = re.match(r"([A-Z]+)\d", t["n"] or "")
    return m.group(1) if m else None


def seq_fit(tracks, heard):
    """Heard songs open a side (or start one track in) and run in tracklist order, at most one skipped."""
    pos = [i for i in positions(tracks, heard) if i is not None]
    if len(pos) < 2 or any(b <= a for a, b in zip(pos, pos[1:])) or sum(b - a - 1 for a, b in zip(pos, pos[1:])) > 1:
        return False
    side = side_of(tracks[pos[0]])
    start = next(i for i, t in enumerate(tracks) if side_of(t) == side) if side else 0
    return pos[0] - start <= 1


def album_auto(tracks, heard_in_order, vinyl):
    """Reason string if one side's songs, IN PLAY ORDER, prove the album; else None.
    Guards against adding an album you don't own from a compilation that shares some of its songs:
    the side must start at (or one track into) a side opener, follow the tracklist in order (one miss allowed),
    and contain at most one song from elsewhere."""
    idx = positions(tracks, heard_in_order)
    if sum(i is None for i in idx) > 1:              # songs from other albums mixed in: a compilation
        return None
    if not seq_fit(tracks, heard_in_order):
        return None
    pos = [i for i in idx if i is not None]
    side = side_of(tracks[pos[0]])
    if vinyl and side:
        side_idx = [i for i, t in enumerate(tracks) if side_of(t) == side]
        got = sum(i in side_idx for i in pos)
        if got == len(side_idx) or (len(side_idx) >= 4 and got >= len(side_idx) - 1):
            return f"side {side} heard in order ({got}/{len(side_idx)})"
        return None
    if len(pos) >= AUTO_MIN_TRACKS:                  # no side layout known: the album's opening run, in order
        return f"first {len(pos)} tracks heard in order"
    return None


def owned_match(c, artist, titles):
    """A record you already own that this side fits (songs in tracklist order; same tolerance as auto-confirm).
    Checked before MusicBrainz so a side of, say, your Best of Cerrone isn't credited to another compilation."""
    # first credited artist: "GRiZ & Eric Krasno" / "Link Wray & The Wraymen" must still find GRiZ / Link Wray records
    a0 = norm(re.split(r"\s*(?:&|,|\+|\band\b|\bfeat\.?|\bft\.?|\bwith\b|\bx\b)\s*", main_artist(artist), maxsplit=1)[0])
    best = None
    for r in c.execute("SELECT * FROM records WHERE status='confirmed' AND tracks != '[]'"):   # incl. as-printed LPs
        if a0 not in norm(r["artist"]):
            continue
        tracks = json.loads(r["tracks"])
        idx = positions(tracks, titles)
        pos = [i for i in idx if i is not None]
        if len(pos) < min(2, len(titles)) or sum(i is None for i in idx) > 1:
            continue
        if any(b <= x for x, b in zip(pos, pos[1:])):
            continue
        if best is None or len(pos) > best[1]:
            best = (r, len(pos))
    return best[0] if best else None


UNRECOGNISED = []   # sides build() couldn't place on a record you own nor auto-confirm (for lookup.scan)


def _unrecognised(artist, evs, mb=None):
    albums = []
    for e in evs:
        a = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", e.get("album") or "").strip()
        if a and a not in albums:
            albums.append(a)
    UNRECOGNISED.append({"artist": main_artist(artist), "titles": [e["title"] for e in evs], "albums": albums,
                         "first": evs[0]["ts"], "last": evs[-1]["ts"], "mb": mb})


def album_handful(tracks, heard_in_order, shazam_albums, title):
    """Reason string if a handful of songs commit to this release even without a whole side (2026-12-08: the side
    layout of the release MusicBrainz offers often isn't your pressing's, and you may drop the needle mid-side):
    HANDFUL+ distinct songs of it in tracklist order (one skipped track allowed), nothing from another record (one
    stray allowed from 4 songs up), and Shazam's album name for the songs agreeing with this release (2/3). Anything
    short of that stays pending and goes to the phone question (lookup.scan)."""
    idx = positions(tracks, heard_in_order)
    pos = []
    for i in idx:
        if i is not None and i not in pos:
            pos.append(i)
    stray = sum(i is None for i in idx)
    if len(pos) < HANDFUL or stray > (1 if len(pos) >= 4 else 0):
        return None
    if any(b <= a for a, b in zip(pos, pos[1:])) or sum(b - a - 1 for a, b in zip(pos, pos[1:])) > 1:
        return None
    names = [a for a in shazam_albums if a]
    agree = sum(1 for a in names if same(a, title))
    if not names or 3 * agree < 2 * len(names):
        return None
    span = f"{tracks[pos[0]].get('n') or pos[0] + 1}–{tracks[pos[-1]].get('n') or pos[-1] + 1}"
    return f"{len(pos)} songs in tracklist order ({span}), Shazam's album agrees ({agree}/{len(names)})"


def norm_pos(n):
    """Track position as printed, upper-cased side letters: MusicBrainz sometimes has 'b5' for B5."""
    return n.upper() if isinstance(n, str) and re.fullmatch(r"[a-z]{1,2}[0-9]{0,2}", n) else n


def build(c, verbose=True):
    """Recompute candidates from all events; keep each record's status."""
    found = {}   # key -> record dict
    UNRECOGNISED.clear()
    AUTO_COMMITTED.clear()

    def merge(key, rec, heard, when, reason, sides=1):
        r = found.setdefault(key, {**rec, "heard": [], "first": when, "last": when, "reason": None, "plays": 0})
        if rec.get("tracks") and not r.get("tracks"):
            # first filed from a lone side (no tracklist), now known better - e.g. both sides of the 45 heard.
            # Keeping the first version lost the sides (Garth Brooks 2026-12-18: tracks [] -> n null in catalog.json)
            r.update(rec)
        r["plays"] += sides                       # one listening side (a 45 heard on both sides = 2)
        r["heard"] += [h for h in heard if not any(same(h, x) for x in r["heard"])]
        r["first"], r["last"] = min(r["first"], when), max(r["last"], when)
        r["reason"] = r["reason"] or reason

    gs = groups(c)
    used = set()
    for i, (artist, evs) in enumerate(gs):
        if i in used:
            continue
        titles = [e["title"] for e in evs]
        when = evs[-1]["ts"]
        try:
            if len(evs) == 1:                                     # one song on a side: a 45?
                own = owned_match(c, artist, titles)
                if own:          # ...unless it's a song on a record you own: a play of that (2026-12-13: Wildflower
                    rec = {"kind": own["kind"], "artist": own["artist"], "title": own["title"], "rgid": own["rgid"],
                           "release_id": own["release_id"], "tracks": json.loads(own["tracks"]), "year": own["year"]}
                    merge(own["key"], rec, titles, when, None)   # sides with one recognised song were "45?" candidates)
                    continue
                pair = next((j for j in range(i + 1, len(gs)) if j not in used and len(gs[j][1]) == 1
                             and same(main_artist(gs[j][0]), main_artist(artist))
                             and 0 < (ts(gs[j][1][0]["ts"]) - ts(evs[0]["ts"])).total_seconds() <= FLIP_WINDOW), None)
                if pair is not None and not (single_side(evs[0]) and single_side(gs[pair][1][0])):
                    pair = None                  # one song heard on each of two LP sides is not a 45
                if pair is not None:
                    # Both sides heard, back to back: that IS the record (2026-12-13). MusicBrainz names it when it
                    # has the single; otherwise it's filed from what was heard, sides in play order. Same title on
                    # both sides = a vocal / instrumental 45.
                    used.add(pair)
                    b = gs[pair][1][0]["title"]
                    twin = same(b, titles[0])
                    rg = resolve_single(c, artist, titles if twin else titles + [b])
                    dg = None
                    if not rg:                          # MusicBrainz first, Discogs second (2026-12-13 simulation)
                        dg, apart = lookup.discogs_release_for(sys.modules[__name__], c, artist, titles if twin else titles + [b], single=True)
                        if apart:                       # Discogs knows both songs, never on one record: two records
                            used.discard(pair)
                            pair = None
                if pair is not None and dg:
                    when = gs[pair][1][-1]["ts"]
                    tr = [t for t in dg["tracks"] if t.get("n")]
                    key = f"discogs:{dg['id']}"
                    rec = {"kind": dg["kind"], "artist": dg.get("artist") or artist, "rgid": None,
                           "title": dg["title"], "release_id": None, "year": dg.get("year"),
                           "tracks": [{"n": t["n"].upper(), "title": t["title"], **({"len": t["len"]} if t.get("len") else {})} for t in tr]}
                    merge(key, rec, [titles[0], b], when, "both sides of the 45 heard (Discogs)", 2)
                    discogs_cover(key, dg)
                    continue
                if pair is not None:
                    when = gs[pair][1][-1]["ts"]
                    if rg:
                        a_first = any(same(p.strip(), titles[0]) for p in re.split(r"\s+/\s+", rg["title"])) or \
                            not any(same(p.strip(), b) for p in re.split(r"\s+/\s+", rg["title"]))
                        reason = "both sides of the 45 heard"
                    else:
                        a_first = True
                        reason = ("both sides of the 45 heard (same title both sides: vocal / instrumental? not in MusicBrainz)"
                                  if twin else "both sides of the 45 heard (not in MusicBrainz: sides in play order)")
                    sa, sb = (titles[0], b) if a_first else (b, titles[0])
                    if twin:
                        sb = f"{sb} (instrumental?)"
                    key = f"rg:{rg['id']}" if rg else f"single:{norm(artist)}|{norm(sa)}"
                    rec = {"kind": '7"', "artist": credit_of(rg) or artist, "rgid": rg and rg["id"],
                           "title": sa if twin else f"{sa} / {sb}", "release_id": None,
                           "tracks": [{"n": "A", "title": sa}, {"n": "B", "title": sb}], "year": None}
                    merge(key, rec, [titles[0], b], when, reason, 2)
                    continue
                rg = resolve_single(c, artist, titles)
                if not rg:                              # a lone side: Discogs may name it - as a CANDIDATE only
                    dg, _ = lookup.discogs_release_for(sys.modules[__name__], c, artist, titles)
                    if dg:
                        key = f"discogs:{dg['id']}"
                        rec = {"kind": dg["kind"], "artist": dg.get("artist") or artist, "rgid": None, "title": dg["title"],
                               "release_id": None, "year": dg.get("year"),
                               "tracks": [{"n": (t["n"] or "").upper() or None, "title": t["title"],
                                           **({"len": t["len"]} if t.get("len") else {})} for t in dg["tracks"]]}
                        merge(key, rec, titles, when, None, 1)
                        continue
                key = f"rg:{rg['id']}" if rg else f"single:{norm(artist)}|{norm(titles[0])}"
                rec = {"kind": '7"', "artist": credit_of(rg) or artist, "rgid": rg and rg["id"],
                       "title": titles[0], "release_id": None, "tracks": [], "year": None}
                merge(key, rec, titles, when, None, 1)
                continue

            own = owned_match(c, artist, titles)
            if own:                                  # plays of a record you own: credit it, no lookup needed
                rec = {"kind": own["kind"], "artist": own["artist"], "title": own["title"], "rgid": own["rgid"],
                       "release_id": own["release_id"], "tracks": json.loads(own["tracks"]), "year": own["year"]}
                merge(own["key"], rec, titles, when, None)
                continue
            rg = resolve_album(c, artist, evs, evs[0].get("album") or "")
            if rg:
                rel = best_release(c, rg["id"], titles) or {"release_id": None, "tracks": [], "vinyl": False, "year": None}
                reason = album_auto(rel["tracks"], titles, rel["vinyl"]) if rel["tracks"] else None
                if not reason and rel["tracks"]:
                    reason = album_handful(rel["tracks"], titles, [e.get("album") for e in evs], rg["title"])
                rec = {"kind": "LP", "artist": main_artist(artist), "title": rg["title"], "rgid": rg["id"],
                       "release_id": rel["release_id"], "tracks": rel["tracks"], "year": rel["year"]}
                merge(f"rg:{rg['id']}", rec, titles, when, reason)
                if not reason:
                    _unrecognised(artist, evs, {"source": "musicbrainz", "id": rg["id"], "title": rg["title"],
                                                "artist": main_artist(artist), "year": rel["year"], "tracks": rel["tracks"],
                                                "url": f"https://musicbrainz.org/release-group/{rg['id']}",
                                                "cover_url": None, "kind": "LP", "rpm": None, "label": None})
            else:
                album = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", evs[0].get("album") or "?").strip()
                rec = {"kind": "LP", "artist": main_artist(artist), "title": album, "rgid": None,
                       "release_id": None, "tracks": [], "year": None}
                merge(f"unresolved:{norm(artist)}|{norm(album)}", rec, titles, when, None)
                _unrecognised(artist, evs)
        except MBError as e:
            print(f"  ! skipped {artist}: {e}", file=sys.stderr)

    changed = []
    c.execute("UPDATE records SET plays=0")       # full recompute from events, same as heard/last_played
    for key, r in found.items():
        c.execute("UPDATE records SET plays=? WHERE key=?", (r["plays"], key))
        old = c.execute("SELECT * FROM records WHERE key=?", (key,)).fetchone()
        if old and old["manual"]:          # added by name: keep it as imported, but record the plays
            heard = json.loads(old["heard"] or "[]")
            heard += [h for h in r["heard"] if not any(same(h, x) for x in heard)]
            c.execute("UPDATE records SET heard=?, last_played=MAX(COALESCE(last_played, ''), ?), "
                      "first_heard=COALESCE(first_heard, ?) WHERE key=?", (json.dumps(heard), r["last"], r["first"], key))
            continue
        heard = json.loads(old["heard"]) if old else []
        heard += [h for h in r["heard"] if not any(same(h, x) for x in heard)]
        status, by = (old["status"], old["confirmed_by"]) if old else ("pending", None)
        if status == "pending" and r["reason"]:
            status, by = "confirmed", "auto"
            changed.append(f"auto-confirmed: {r['artist']} — {r['title']} ({r['reason']})")
            AUTO_COMMITTED.append((key, r))
        elif not old:
            changed.append(f"new candidate: {r['artist']} — {r['title']}")
        c.execute("""INSERT INTO records (key, kind, artist, title, year, rgid, release_id, status, confirmed_by,
                         reason, tracks, heard, first_heard, last_played)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(key) DO UPDATE SET kind=CASE WHEN records.manual THEN records.kind ELSE excluded.kind END,
                         artist=excluded.artist, title=excluded.title,
                         year=excluded.year, rgid=excluded.rgid, release_id=excluded.release_id,
                         status=excluded.status, confirmed_by=excluded.confirmed_by,
                         reason=COALESCE(records.reason, excluded.reason),
                         tracks=CASE WHEN excluded.tracks = '[]' THEN records.tracks ELSE excluded.tracks END,
                         heard=excluded.heard, first_heard=MIN(records.first_heard, excluded.first_heard),
                         last_played=MAX(records.last_played, excluded.last_played)""",
                  (key, r["kind"], r["artist"], r["title"], r["year"], r["rgid"], r["release_id"], status, by,
                   r["reason"], json.dumps(r["tracks"]), json.dumps(heard), r["first"], r["last"]))
    stale = [k for (k,) in c.execute("SELECT key FROM records WHERE status='pending' AND manual=0") if k not in found]
    for k in stale:                       # e.g. a "45?" that became an LP side once more songs played
        c.execute("DELETE FROM records WHERE key=?", (k,))
    c.commit()
    if verbose:
        for line in changed:
            print("  " + line)
    return changed


# ---------- 45s accepted in the fortyfive intake app ----------

def pull_45s(c):
    """Mirror singles accepted in the fortyfive app (label photos -> MusicBrainz) into the catalog as 7" records.
    The app is the source of truth for these: removing one there removes it here. Never blocks a sync."""
    try:
        with urllib.request.urlopen(FORTYFIVE, timeout=10) as r:
            feed = json.load(r)
    except Exception as e:
        print(f"  45s intake app unavailable ({e}); skipped", file=sys.stderr)
        return []
    changed, keys = [], set()
    base = FORTYFIVE.rsplit("/", 1)[0]
    for r in feed:
        mbz = r.get("musicbrainz") or {}
        rg = mbz.get("release_group")
        # no MusicBrainz match: filed as printed on the label (same key shape as a played, unresolved 45)
        key = f"rg:{rg}" if rg else f"single:{norm(r['artist'])}|{norm(r['a_side'])}"
        keys.add(key)
        if r.get("art"):                   # label crop from the photos: the cover for unmatched records
            path = local_cover(key)
            if not path.exists():
                try:
                    with urllib.request.urlopen(base + r["art"], timeout=20) as resp:
                        data = resp.read()
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                except Exception as e:
                    print(f"  label art for {r['artist']} unavailable ({e})", file=sys.stderr)
        old = c.execute("SELECT status, confirmed_by FROM records WHERE key=?", (key,)).fetchone()
        if old and (old["status"] == "rejected" or (old["status"] == "confirmed" and old["confirmed_by"] != "fortyfive")):
            continue                       # rejected by hand, or already owned via plays/import: leave it alone
        a, b = r["a_side"], r.get("b_side") or ""
        title = a + (f" / {b}" if b and not same(a, b) else "")
        tracks = r.get("tracks") or [{"n": "A", "title": a}] + ([{"n": "B", "title": b}] if b else [])
        if not old or old["status"] != "confirmed":
            changed.append(f'45 added: {r["artist"]} — {title}')
        c.execute("""INSERT INTO records (key, kind, artist, title, year, rgid, release_id, status, confirmed_by,
                         reason, tracks, manual, shelf, shelf_pos)
                     VALUES (?, '7"', ?, ?, ?, ?, ?, 'confirmed', 'fortyfive', 'label photos', ?, 1, ?, ?)
                     ON CONFLICT(key) DO UPDATE SET kind='7"', artist=excluded.artist, title=excluded.title,
                         year=excluded.year, release_id=excluded.release_id, status='confirmed',
                         confirmed_by='fortyfive', reason='label photos', tracks=excluded.tracks, manual=1,
                         shelf=excluded.shelf, shelf_pos=excluded.shelf_pos""",
                  (key, r["artist"], title, r.get("year") or None, rg, mbz.get("release"),
                   json.dumps(tracks), FORTYFIVE_SHELF, r["id"]))
    for old in c.execute("SELECT key, artist, title FROM records WHERE confirmed_by='fortyfive'").fetchall():
        if old["key"] not in keys:         # removed in the app
            c.execute("DELETE FROM records WHERE key=?", (old["key"],))
            local_cover(old["key"]).unlink(missing_ok=True)
            changed.append(f'45 removed: {old["artist"]} — {old["title"]}')
    c.commit()
    for line in changed:
        print("  " + line)
    return changed


# ---------- publishing ----------

def local_cover(key):
    """Our own cover image for a record (a label crop from the 45s photos), by catalog key."""
    return DOCS / "covers" / f"45-{hashlib.sha1(key.encode()).hexdigest()[:12]}.jpg"


def cover(rec):
    """Fetch a 250px front cover from the Cover Art Archive into docs/covers; return its site path.
    A local cover (label photo) wins."""
    local = local_cover(rec["key"])
    if local.exists():
        return f"covers/{local.name}"
    if not rec["rgid"]:
        return None
    path = DOCS / "covers" / f"{rec['rgid']}.jpg"
    if path.exists():
        return f"covers/{path.name}"
    for kind, mbid in (("release-group", rec["rgid"]), ("release", rec["release_id"])):
        if not mbid:
            continue
        try:
            req = urllib.request.Request(f"https://coverartarchive.org/{kind}/{mbid}/front-250", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                data = r.read()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return f"covers/{path.name}"
        except OSError:                          # URLError, timeouts, a reset connection: no cover this time
            continue
    return None


def export(c):
    c.execute("UPDATE records SET added=? WHERE status='confirmed' AND added IS NULL",   # newly confirmed: now
              (dt.datetime.now(TZ).isoformat(timespec="seconds"),))
    c.commit()
    albums = []
    for r in c.execute("SELECT * FROM records WHERE status='confirmed' ORDER BY artist COLLATE NOCASE, year, title"):
        heard = json.loads(r["heard"])
        # no tracklist (filed from what was heard): positions in play order - a single's sides A, B..., else 1, 2...
        # (a null position broke the catalog contract and kept the record out of the archive's music library)
        tracks = json.loads(r["tracks"]) or [{"n": chr(65 + i) if r["kind"] in ('7"', '12"') else str(i + 1), "title": h}
                                             for i, h in enumerate(heard)]
        albums.append({
            "id": r["key"], "kind": r["kind"], "rpm": rpm_of(r), "added": r["added"],
            **({"visitor": True} if r["visitor"] else {}),
            "artist": r["artist"], "title": r["title"], "year": r["year"],
            "cover": cover(r),
            "tracks": [{"n": norm_pos(t["n"]), "title": t["title"], **({"len": t["len"]} if t.get("len") else {}),
                        "heard": any(same(h, t["title"]) for h in heard)} for t in tracks],
            "last_played": (r["last_played"] or "")[:10] or None,
            "plays": r["plays"] or 0,
            "shelf": r["shelf"], "shelf_pos": r["shelf_pos"],
            **({"genre": r["genre"]} if r["genre"] else {}),
            **({"genres": json.loads(r["genres"])[1:]} if r["genres"] and len(json.loads(r["genres"])) > 1 else {}),
            **({"styles": json.loads(r["styles"])} if r["styles"] and json.loads(r["styles"]) else {}),
            "musicbrainz": f"https://musicbrainz.org/release-group/{r['rgid']}" if r["rgid"] else None,
        })
    return {"version": 1, "generated": dt.datetime.now(TZ).strftime("%Y-%m-%d"), "count": len(albums), "albums": albums}


PLAYS = DB.parent / "plays.json"          # served live (Funnel /plays.json via vinyl-beacon); NOT in git
PLAY_REFRESH_SECS = 24 * 3600              # play-only changes reach the pages repo at most this often


def write_plays(cat):
    """Play-derived fields (last played, heard tracks) for the page to overlay on catalog.json. Atomic write."""
    recs = {}
    for a in cat["albums"]:
        heard = [i for i, t in enumerate(a["tracks"]) if t["heard"]]
        if heard or a["last_played"] or a.get("plays"):
            recs[a["id"]] = {"last_played": a["last_played"], "heard": heard, "ntracks": len(a["tracks"]),
                             "plays": a.get("plays", 0)}
    body = {"version": 1, "generated": dt.datetime.now(TZ).isoformat(timespec="seconds"), "records": recs}
    old = json.loads(PLAYS.read_text()) if PLAYS.exists() else {}
    if old.get("records") == recs:
        return False
    tmp = PLAYS.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, ensure_ascii=False) + "\n")
    os.replace(tmp, PLAYS)
    return True


def structure(cat):
    """catalog.json minus everything that changes just because a record was played."""
    return {**cat, "generated": None, "albums": [
        {**{k: v for k, v in a.items() if k not in ("last_played", "plays")}, "tracks": [{k: v for k, v in t.items() if k != "heard"}
                                                                          for t in a["tracks"]]}
        for a in cat.get("albums", [])]}


def publish(c, dry=False):
    cat = export(c)
    DOCS.mkdir(exist_ok=True)
    write_plays(cat)
    path = DOCS / "catalog.json"
    old = json.loads(path.read_text()) if path.exists() else {}
    if {**old, "generated": None} == {**cat, "generated": None}:
        print("catalog unchanged; nothing to publish")
        return False
    plays_only = structure(old) == structure(cat)
    if plays_only and path.exists() and time.time() - path.stat().st_mtime < PLAY_REFRESH_SECS:
        print("only play data changed: served live via plays.json; pages repo refresh is daily")
        return False
    if dry:
        print(json.dumps(cat, indent=1)[:3000])
        return False
    path.write_text(json.dumps(cat, indent=1, ensure_ascii=False) + "\n")
    git = lambda *a: subprocess.run(["git", "-C", str(REPO), *a], check=True, capture_output=True, text=True)
    git("add", "docs")
    if not git("status", "--porcelain", "docs").stdout.strip():
        print("no changes")
        return False
    git("commit", "-q", "-m", f"Catalog: {cat['count']} records" + (" (daily play refresh)" if plays_only else ""))
    git("push", "-q", "origin", "main")
    try:                                    # private Forgejo mirror (chombo); never blocks publishing
        subprocess.run(["git", "-C", str(REPO), "push", "-q", "forgejo", "main"], check=True,
                       capture_output=True, text=True, timeout=60)
    except Exception as e:
        print(f"forgejo mirror push failed: {e}", file=sys.stderr)
    print(f"published {cat['count']} records")
    return True


# ---------- CLI ----------

def show_row(r, detail=False):
    heard = json.loads(r["heard"])
    tracks = json.loads(r["tracks"])
    have = f"{sum(any(same(h, t['title']) for h in heard) for t in tracks)}/{len(tracks)} tracks heard" if tracks else f"{len(heard)} heard"
    print(f"{r['id']:>4}  {r['status']:<9} {r['kind']:<3} {r['artist']} — {r['title']}"
          f"{' (' + r['year'] + ')' if r['year'] else ''}{'  [VISITOR]' if r['visitor'] else ''}  [{have}; last {(r['last_played'] or '')[:10]}]")
    if r["reason"]:
        print(f"{'':>16}auto: {r['reason']}")
    if detail:
        for t in tracks or [{"n": "", "title": h} for h in heard]:
            mark = "♪" if any(same(h, t["title"]) for h in heard) else " "
            print(f"{'':>8}{mark} {t['n'] or '':>4}  {t['title']}")
        if r["rgid"]:
            print(f"{'':>8}https://musicbrainz.org/release-group/{r['rgid']}")


def cmd_sync(a, c):
    if not a.no_pull:
        print(f"pulled {pull(c)} new events from FivePis")
    me = sys.modules[__name__]
    lookup.apply_answers(me, c)        # your answers to earlier "unrecognised record" pushes (and Undo / Guest)
    build(c)
    lookup.announce(me, c, AUTO_COMMITTED)   # auto-confirmed this sync: push "Added" with Undo / Guest / Name
    pull_45s(c)
    lookup.scan(me, c, UNRECOGNISED)   # finished sides nobody recognised: staged lookup -> push
    try:                               # new records get a genre within a sync or two (few, paced requests)
        genres.fill(me, c, limit=GENRES_PER_SYNC, verbose=False)
    except Exception as e:
        print(f"genres: {e}", file=sys.stderr)
    if a.publish:
        publish(c)


def cmd_list(a, c):
    where = {"pending": "status='pending'", "all": "1", "confirmed": "status='confirmed'"}[a.which]
    for r in c.execute(f"SELECT * FROM records WHERE {where} ORDER BY artist COLLATE NOCASE, title"):
        show_row(r)


def cmd_show(a, c):
    r = c.execute("SELECT * FROM records WHERE id=?", (a.id,)).fetchone() or sys.exit("no such record")
    show_row(r, detail=True)


def cmd_set(a, c, status):
    for i in a.ids:
        cur = c.execute("UPDATE records SET status=?, confirmed_by=? WHERE id=?",
                        (status, "manual" if status == "confirmed" else None, i))
        if getattr(a, "single", False):
            c.execute("UPDATE records SET kind='7\"' WHERE id=?", (i,))
        print(f"{i}: {status}" if cur.rowcount else f"{i}: no such record")
    c.commit()



def cmd_visitor(a, c):
    """Mark records a guest brought (not ours): kept for identification, hidden on the page, never requestable.
    A pending record is confirmed at the same time, since it really was played."""
    for i in a.ids:
        r = c.execute("SELECT * FROM records WHERE id=?", (i,)).fetchone()
        if not r:
            print(f"{i}: no such record"); continue
        c.execute("UPDATE records SET visitor=? WHERE id=?", (0 if a.off else 1, i))
        note = ""
        if not a.off and r["status"] != "confirmed":
            c.execute("UPDATE records SET status='confirmed', confirmed_by='manual' WHERE id=?", (i,))
            note = f" (was {r['status']}; now confirmed)"
        print(f"{i}: {r['artist']} — {r['title']}: {'ours again' if a.off else 'VISITOR'}{note}")
    c.commit()


def cmd_lookups(a, c):
    c.executescript(lookup.SCHEMA)
    for r in c.execute("SELECT * FROM lookups ORDER BY id DESC LIMIT 20"):
        best = json.loads(r["best"]) if r["best"] else None
        print(f"#{r['id']:<4} {r['status']:<9} {r['artist']} ({len(json.loads(r['titles']))} songs, {(r['last'] or r['created'])[:16]})"
              f"  best: {(best['source'] + ' ' + best['title']) if best else '-'}  answer: {r['answer'] or '-'}  -> {r['record_key'] or ''}")


def cmd_visitors(a, c):
    rows = c.execute("SELECT * FROM records WHERE visitor=1 ORDER BY added DESC").fetchall()
    for r in rows:
        show_row(r)
    print(f"{len(rows)} visitor record(s)")


def cmd_rpm(a, c):
    cur = c.execute("UPDATE records SET rpm=? WHERE id=?", (a.rpm, a.id))
    c.commit()
    print(f"{a.id}: {a.rpm} RPM" if cur.rowcount else f"{a.id}: no such record")


def cmd_kind(a, c):
    cur = c.execute("UPDATE records SET kind=?, manual=1 WHERE id=?", (a.kind, a.id))   # manual: sync won't revert it
    c.commit()
    print(f"{a.id}: {a.kind}" if cur.rowcount else f"{a.id}: no such record")


ALIASES = {"first": "1", "1st": "1", "one": "1", "second": "2", "2nd": "2", "two": "2", "three": "3",
           "ii": "2", "iii": "3", "iv": "4", "vi": "6",
           "vol": "volume", "pt": "part", "the": ""}


def title_tier(found, wanted):
    """2 = same album title (word order/aliases aside, e.g. "Mack the Knife: Ella in Berlin"), 1 = loose, 0 = no.
    Keeps parentheses so "(Volume One)" and "(Volume Two)" stay different."""
    words = lambda x: sorted(w for w in (ALIASES.get(t, t) for t in norm(x, keep_paren=True).split()) if w)
    if words(found) == words(wanted):
        return 2
    f, w = norm(found, keep_paren=True), norm(wanted, keep_paren=True)
    return 1 if same(found, wanted) and difflib.SequenceMatcher(None, f, w).ratio() >= 0.75 else 0


def find_album(c, artist, album):
    """Best MusicBrainz release group for artist + album (albums preferred over singles/EPs), or None."""
    a = main_artist(artist)
    rank = {"Album": 3, "EP": 1, "Single": 0}

    def score(g):
        credit = " ".join(x.get("name", "") for x in g.get("artist-credit", []))
        year = int((g.get("first-release-date") or "9999")[:4] or 9999)
        return (title_tier(g.get("title"), album), same(main_artist(credit), a),
                rank.get(g.get("primary-type"), 1), -year, g.get("score", 0))   # originals over reissues

    for query in (f"releasegroup:{q(album)} AND artist:{q(a)}",                  # exact phrase
                  f"releasegroup:({norm(album)}) AND artist:{q(a)}"):            # any word order / punctuation
        res = mb(c, "release-group", query=query, limit=25)
        ok = [g for g in res.get("release-groups", []) if score(g)[0] and score(g)[1]]
        if ok:
            return max(ok, key=score)
    return None


UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def review_reason(rg, album, rel):
    """Why a name match shouldn't be added unattended (None = looks safe)."""
    year = int((rg.get("first-release-date") or "0")[:4] or 0)
    comp = "Compilation" in (rg.get("secondary-types") or [])
    if not rel["vinyl"]:
        return "no vinyl release on MusicBrainz (likely a CD/digital-era edition)"
    if comp and year >= 1990:
        return f"compilation dated {year}"
    if title_tier(rg.get("title"), album) < 2:
        return f'title only loosely matches ("{rg.get("title")}")'
    return None


def add_album(c, artist, album, dry=False, rgid=None, force=False):
    """Add one owned record by name (or pinned MusicBrainz release-group id).
    Returns (status, description); status 'review' = found but not trusted enough to add unattended."""
    if rgid:
        rg = mb(c, f"release-group/{rgid}", inc="artist-credits")
    else:
        rg = find_album(c, artist, album)
    if not rg:
        return "notfound", f"{artist} — {album}"
    credit = " ".join(x.get("name", "") + x.get("joinphrase", "") for x in rg.get("artist-credit", [])).strip() or artist
    credit = re.sub(r"\s+", " ", credit)
    key = f"rg:{rg['id']}"
    year = (rg.get("first-release-date") or "")[:4]
    desc = f"{credit} — {rg['title']} ({year or '?'}, {rg.get('primary-type')})"
    old = c.execute("SELECT status FROM records WHERE key=?", (key,)).fetchone()
    if old and old["status"] == "confirmed":
        return "have", desc
    rel = best_release(c, rg["id"], []) or {"release_id": None, "tracks": [], "vinyl": False, "year": None}
    why = None if (rgid or force) else review_reason(rg, album, rel)
    if why:
        return "review", f"{desc}  <- REVIEW: {why}"
    if dry:
        return "would-add", desc
    kind = '7"' if rg.get("primary-type") == "Single" else "LP"
    c.execute("""INSERT INTO records (key, kind, artist, title, year, rgid, release_id, status, confirmed_by, tracks, manual)
                 VALUES (?,?,?,?,?,?,?, 'confirmed', 'manual', ?, 1)
                 ON CONFLICT(key) DO UPDATE SET status='confirmed', confirmed_by='manual'""",
              (key, kind, credit, rg["title"], year or rel["year"], rg["id"], rel["release_id"], json.dumps(rel["tracks"])))
    c.commit()
    return "added", f"{desc} [{len(rel['tracks'])} tracks]"


def cmd_add(a, c):
    status, desc = add_album(c, a.artist, a.album, force=True)   # explicit single add: trust the user
    print(f"{status}: {desc}")
    if status == "notfound":
        sys.exit(1)


def cmd_import(a, c):
    """Bulk add from a text file: one "Artist | Album" per line; '#' comments and '?' (unconfirmed) lines skipped."""
    lines = [l.strip() for l in open(a.file, encoding="utf-8")]
    todo = [l for l in lines if l and not l.startswith(("#", "?")) and "|" in l]
    skipped = [l for l in lines if l.startswith("?")]
    tally = {}
    for l in todo:
        parts = [x.strip() for x in l.split("|")]
        artist, album = parts[0], parts[1]
        rgid = next((p[3:] for p in parts[2:] if p.startswith("rg=") and UUID.match(p[3:])), None)
        try:
            status, desc = add_album(c, artist, album, dry=not a.apply, rgid=rgid, force=a.include_review)
        except MBError as e:
            status, desc = "error", f"{artist} — {album}: {e}"
        tally[status] = tally.get(status, 0) + 1
        mark = {"added": "+", "would-add": "+", "have": "=", "notfound": "?", "error": "!", "review": "~"}[status]
        print(f"{mark} {desc}" + ("" if status != "notfound" else "   <- NOT FOUND: fix spelling in the file"))
    print("\n" + ", ".join(f"{v} {k}" for k, v in tally.items()) + (f", {len(skipped)} unconfirmed (?) skipped" if skipped else ""))
    if tally.get("review"):
        print("~ = needs a look: pin the right one with '| rg=<musicbrainz id>' on its line, or add all with --include-review")
    if not a.apply:
        print("dry run; re-run with --apply to add them")


def cmd_retrack(a, c):
    """Re-pick each record's tracklist release (after a selection fix); only manual adds and played records with an MB id."""
    changed = 0
    for r in c.execute("SELECT * FROM records WHERE rgid IS NOT NULL AND status='confirmed'").fetchall():
        rel = best_release(c, r["rgid"], json.loads(r["heard"]))
        if not rel:
            continue
        old = len(json.loads(r["tracks"]))
        if rel["release_id"] != r["release_id"] and len(rel["tracks"]) != old:
            c.execute("UPDATE records SET release_id=?, tracks=? WHERE id=?",
                      (rel["release_id"], json.dumps(rel["tracks"]), r["id"]))
            changed += 1
            print(f"{r['artist']} — {r['title']}: {old} -> {len(rel['tracks'])} tracks")
    c.commit()
    print(f"{changed} tracklists updated")


def cmd_lengths(a, c):
    """Backfill track lengths: MusicBrainz records from the cached release-group browse (the same request
    best_release makes, so normally no network), Discogs records from the release (or its master's main release)."""
    MB_GAP[0] = max(MB_GAP[0], a.pace)              # conservative: cached responses cost nothing, misses wait
    lookup.GAP["api.discogs.com"] = max(lookup.GAP.get("api.discogs.com", 1.0), a.pace)
    total = recs = 0
    for r in c.execute("SELECT * FROM records WHERE status='confirmed' AND tracks != '[]'").fetchall():
        tracks = json.loads(r["tracks"])
        if all(t.get("len") for t in tracks):
            continue
        found = []
        try:
            if r["rgid"] and r["release_id"]:
                res = mb(c, "release", **{"release-group": r["rgid"], "inc": "media recordings", "limit": 100})
                rel = next((x for x in res.get("releases", []) if x["id"] == r["release_id"]), None)
                found = [{"title": t.get("title"), **mb_len(t)}
                         for m in (rel or {}).get("media", []) for t in m.get("tracks", [])]
            elif r["key"].startswith("discogs:"):
                found = lookup.discogs_lengths(c, r["key"].split(":", 1)[1])
        except Exception as e:
            print(f"  ! {r['artist']} — {r['title']}: {e}")
            continue
        n = add_lengths(tracks, found)
        if n:
            recs += 1
            total += n
            if not a.dry_run:
                c.execute("UPDATE records SET tracks=? WHERE id=?", (json.dumps(tracks), r["id"]))
        missing = sum(not t.get("len") for t in tracks)
        if n or a.verbose:
            print(f"{r['id']:4} {r['artist']} — {r['title']}: +{n}" + (f" ({missing} still unknown)" if missing else ""), flush=True)
    c.commit()
    print(f"{'would add' if a.dry_run else 'added'} {total} track length(s) on {recs} record(s)")


GENRES_PER_SYNC = 5


def cmd_genres(a, c):
    n, tried = genres.fill(sys.modules[__name__], c, limit=a.limit, pace=a.pace, force=a.force, dry=a.dry_run)
    print(f"{'would set' if a.dry_run else 'set'} a genre on {n} of {tried} record(s)")
    rows = c.execute("SELECT genre, count(*) n FROM records WHERE status='confirmed' GROUP BY 1 ORDER BY 2 DESC")
    print("  " + " · ".join(f"{r['genre'] or '(none)'} {r['n']}" for r in rows))


def cmd_genre(a, c):
    g = next((x for x in genres.CATEGORIES if x.lower() == a.genre.lower()), None)
    if not g:
        sys.exit(f"genre must be one of: {', '.join(genres.CATEGORIES)}")
    r = c.execute("SELECT * FROM records WHERE id=?", (a.id,)).fetchone()
    if not r:
        sys.exit(f"no record {a.id}")
    old = json.loads(r["genres"] or "[]")
    c.execute("UPDATE records SET genre=?, genres=?, genre_src='manual' WHERE id=?",
              (g, json.dumps([g] + [x for x in old if x != g]), a.id))
    c.commit()
    print(f"{r['artist']} — {r['title']}: {r['genre'] or '(none)'} -> {g} (manual)")


def cmd_shelf_order(a, c):
    """Suggested shelving: genre, then artist A-Z (ignoring a leading "The"), then year."""
    key = lambda s: re.sub(r"^the\s+", "", norm(s))
    rows = c.execute("SELECT * FROM records WHERE status='confirmed' AND visitor=0").fetchall()
    rows = [r for r in rows if not a.kind or (r["kind"] == 'LP') == (a.kind == "lp")]
    rows.sort(key=lambda r: (r["genre"] or "~", key(main_artist(r["artist"])), r["year"] or "", norm(r["title"])))
    cur = None
    for r in rows:
        if r["genre"] != cur:
            cur = r["genre"]
            print(f"\n## {cur or '(no genre yet)'}")
        print(f"  {r['artist']} — {r['title']}" + (f" ({r['year']})" if r["year"] else "") +
              (f"   [now: {r['shelf']}]" if r["shelf"] else ""))


def find_record(c, artist, title):
    """The confirmed record best matching artist + title, or None."""
    best = None
    for r in c.execute("SELECT * FROM records WHERE status='confirmed'"):
        if not (same(main_artist(r["artist"]), main_artist(artist)) or norm(main_artist(artist)) in norm(r["artist"])):
            continue
        tier = title_tier(r["title"], title) or (1 if same(r["title"], title) else 0)
        if tier and (best is None or tier > best[0]):
            best = (tier, r)
    return best[1] if best else None


def cmd_shelves(a, c):
    """Load locations from a file: "## Shelf name" headers, then "Artist | Album" lines in left-to-right order."""
    shelf, pos, done, missing = None, 0, 0, []
    for line in open(a.file, encoding="utf-8"):
        line = line.strip()
        if line.startswith("## "):
            shelf, pos = line[3:].strip(), 0
        elif "|" in line and not line.startswith(("#", "?")) and shelf:
            artist, title = (x.strip() for x in line.split("|")[:2])
            pos += 1
            r = find_record(c, artist, title)
            if r:
                c.execute("UPDATE records SET shelf=?, shelf_pos=? WHERE id=?", (shelf, pos, r["id"]))
                done += 1
            else:
                missing.append(f"{shelf}: {artist} — {title}")
    c.commit()
    print(f"located {done} records")
    for m in missing:
        print("  ? not in catalog:", m)
    unplaced = c.execute("SELECT artist, title FROM records WHERE status='confirmed' AND shelf IS NULL").fetchall()
    if unplaced:
        print(f"{len(unplaced)} confirmed records have no shelf yet:", "; ".join(f"{r[0]} — {r[1]}" for r in unplaced))


def cmd_locate(a, c):
    """Put one record on a shelf: at the end, or right after another record."""
    if a.after:
        ref = c.execute("SELECT shelf, shelf_pos FROM records WHERE id=?", (a.after,)).fetchone() or sys.exit("no such record")
        shelf, pos = ref["shelf"], (ref["shelf_pos"] or 0) + 0.5
    else:
        shelf = a.shelf or sys.exit("give a shelf name or --after ID")
        pos = (c.execute("SELECT MAX(shelf_pos) FROM records WHERE shelf=?", (shelf,)).fetchone()[0] or 0) + 1
    c.execute("UPDATE records SET shelf=?, shelf_pos=? WHERE id=?", (shelf, pos, a.id))
    c.commit()
    print(f"{a.id}: {shelf} (position {pos})")


def cmd_have(a, c):
    hits = 0
    for r in c.execute("SELECT * FROM records WHERE status!='rejected'"):
        heard = json.loads(r["heard"])
        for t in json.loads(r["tracks"]) or [{"n": "", "title": h} for h in heard]:
            if norm(a.query) in norm(t["title"]) or norm(a.query) in norm(r["artist"]):
                hits += 1
                flag = "" if r["status"] == "confirmed" else f"  ({r['status']})"
                print(f"♪ {t['title']} — {r['artist']}, {r['title']} [{r['kind']}]{flag}")
    if not hits:
        print("not in the catalog (yet)")


def main():
    p = argparse.ArgumentParser(prog="vinyl", description=__doc__.split("\n\n")[0])
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("sync", help="pull FivePis events, update candidates, auto-confirm")
    s.add_argument("--no-pull", action="store_true", help="rebuild from local events only")
    s.add_argument("--publish", action="store_true", help="publish afterwards if the catalog changed")
    s.set_defaults(f=cmd_sync)
    for name, which in (("pending", "pending"), ("list", "all"), ("confirmed", "confirmed")):
        sp.add_parser(name, help=f"show {which} records").set_defaults(f=cmd_list, which=which)
    s = sp.add_parser("show", help="show one record with its tracklist"); s.add_argument("id", type=int); s.set_defaults(f=cmd_show)
    s = sp.add_parser("confirm", help="confirm records by id"); s.add_argument("ids", type=int, nargs="+")
    s.add_argument("--single", action="store_true", help='mark as a 7" single'); s.set_defaults(f=lambda a, c: cmd_set(a, c, "confirmed"))
    s = sp.add_parser("reject", help="reject records by id (wrong ID / not mine)"); s.add_argument("ids", type=int, nargs="+")
    s.set_defaults(f=lambda a, c: cmd_set(a, c, "rejected"))
    s = sp.add_parser("add", help="add a record you own by artist + album"); s.add_argument("artist"); s.add_argument("album")
    s.set_defaults(f=cmd_add)
    s = sp.add_parser("import", help='bulk add "Artist | Album" lines from a file (dry run unless --apply)')
    s.add_argument("file"); s.add_argument("--apply", action="store_true")
    s.add_argument("--include-review", action="store_true", help="also add matches flagged for review")
    s.set_defaults(f=cmd_import)
    s = sp.add_parser("shelves", help="load shelf locations from a file (## Shelf, then Artist | Album lines)")
    s.add_argument("file"); s.set_defaults(f=cmd_shelves)
    s = sp.add_parser("locate", help='put a record on a shelf: vinyl locate ID "Shelf" | --after ID')
    s.add_argument("id", type=int); s.add_argument("shelf", nargs="?"); s.add_argument("--after", type=int)
    s.set_defaults(f=cmd_locate)
    s = sp.add_parser("kind", help='set a record format: vinyl kind ID LP|7"|12"')
    s.add_argument("id", type=int); s.add_argument("kind", choices=["LP", '7"', '12"']); s.set_defaults(f=cmd_kind)
    s = sp.add_parser("visitor", help="mark records a guest brought (not ours): vinyl visitor ID... [--off]")
    s.add_argument("ids", type=int, nargs="+"); s.add_argument("--off", action="store_true", help="it's ours after all")
    s.set_defaults(f=cmd_visitor)
    sp.add_parser("visitors", help="list visitor records").set_defaults(f=cmd_visitors)
    sp.add_parser("lookups", help="recent unrecognised-record questions and answers").set_defaults(f=cmd_lookups)
    sp.add_parser("lookup-test", help="send a test question to your phone (nothing gets filed)").set_defaults(
        f=lambda a, c: lookup.test(sys.modules[__name__], c))
    s = sp.add_parser("rpm", help="set a record's playing speed: vinyl rpm ID 33|45")
    s.add_argument("id", type=int); s.add_argument("rpm", type=int, choices=[33, 45]); s.set_defaults(f=cmd_rpm)
    sp.add_parser("retrack", help="re-pick tracklists after a release-selection fix").set_defaults(f=cmd_retrack)
    s = sp.add_parser("lengths", help="backfill track lengths (hints for vinyl-id) from MusicBrainz/Discogs")
    s.add_argument("--dry-run", action="store_true"); s.add_argument("-v", "--verbose", action="store_true")
    s.add_argument("--pace", type=float, default=3.0, help="min seconds between uncached API requests (default 3)")
    s.set_defaults(f=cmd_lengths)
    s = sp.add_parser("genres", help="fill in genres (Discogs list; MusicBrainz fallback), paced")
    s.add_argument("--pace", type=float, default=3.0); s.add_argument("--limit", type=int)
    s.add_argument("--force", action="store_true", help="redo all except manual"); s.add_argument("--dry-run", action="store_true")
    s.set_defaults(f=cmd_genres)
    s = sp.add_parser("genre", help='set a record\'s genre by hand: vinyl genre ID "Funk / Soul"')
    s.add_argument("id", type=int); s.add_argument("genre"); s.set_defaults(f=cmd_genre)
    s = sp.add_parser("shelf-order", help="suggested shelving: genre, then artist, then year")
    s.add_argument("--kind", choices=["lp", "single"], help="only LPs, or only 7\"/12\" singles"); s.set_defaults(f=cmd_shelf_order)
    s = sp.add_parser("have", help="do I have this song/artist?"); s.add_argument("query"); s.set_defaults(f=cmd_have)
    s = sp.add_parser("publish", help="write docs/catalog.json, commit, push"); s.add_argument("--dry-run", action="store_true")
    s.set_defaults(f=lambda a, c: publish(c, a.dry_run))
    a = p.parse_args()
    a.f(a, db())


if __name__ == "__main__":
    main()
