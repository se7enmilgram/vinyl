"""Staged lookup for listening sides that don't match the catalog, and the push that asks about them.

Order (stop at the first stage whose tracklist fits the played side IN ORDER):
  0. local   - your own catalog (vinyl.owned_match in build): a match never reaches this module at all
  1. MusicBrainz - the candidate build() already resolved (no new requests)
  2. Discogs - vinyl releases by artist + played track titles (needs DISCOGS_TOKEN)
  3. Apple Music catalog (iTunes Search/Lookup API)
  4. Wikipedia "Track listing" sections
A confident best fit is FILED on its own (2026-12-08, `confident()`: HANDFUL+ songs in order, the whole side on
it bar one stray, Shazam's album name agreeing) and announced like vinyl.py's auto-confirms: "Added: X
[Undo] [Type the right name] [Guest's record]" (announce(); status 'committed'). Anything less goes to your phone
(HA_LOOKUP_WEBHOOK) as "is it this? [Yes] [Type the name] [Guest's record] [No]". Answers (answer.py ->
lookups.answer) are applied on the next sync. Every response is cached in mb_cache (30 days) and each host is rate-limited.
"""
import datetime as dt, hashlib, json, os, re, time, urllib.error, urllib.parse, urllib.request

UA = "vinyl-catalog-lookup/1.0 ( https://github.com/se7enmilgram/vinyl )"
DISCOGS_TOKEN = os.environ.get("DISCOGS_TOKEN", "").strip()
HA_LOOKUP_WEBHOOK = os.environ.get("HA_LOOKUP_WEBHOOK", "").strip()
PAGE_URL = "https://se7enmilgram.github.io/vinyl/"
MIN_TRACKS = 3                 # sides shorter than this are 45s (the label-photo intake handles those)
RECENT_HOURS = 24              # only ask about sides played this recently
GAP = {"api.discogs.com": 1.2, "itunes.apple.com": 3.0, "en.wikipedia.org": 1.0}
CACHE_DAYS = 30
SOURCE_RANK = {"musicbrainz": 0, "discogs": 1, "apple": 2, "wikipedia": 3}

SCHEMA = """
CREATE TABLE IF NOT EXISTS lookups (
  id INTEGER PRIMARY KEY,
  sig TEXT UNIQUE,              -- artist|first play time: one per listening side
  artist TEXT, titles TEXT, albums TEXT, first TEXT, last TEXT,
  status TEXT,                  -- asked | answered | filed | declined | guest | failed
  best TEXT,                    -- the candidate we asked about (JSON) or NULL
  tried TEXT,                   -- which stages ran
  answer TEXT,                  -- {"action": yes|name|guest|no, "text": ...}
  record_key TEXT,              -- what got filed
  created TEXT, updated TEXT
);
"""

_last_hit = {}


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _get(c, url, headers=None, cache_key=None):
    """GET JSON with a per-host gap and a 30-day cache in mb_cache (keyed without credentials)."""
    key = cache_key or url
    row = c.execute("SELECT body, fetched FROM mb_cache WHERE url=?", (key,)).fetchone()
    if row:
        try:
            age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(row[1])
            if age.days < CACHE_DAYS:
                return json.loads(row[0])
        except (TypeError, ValueError):
            pass
    host = urllib.parse.urlparse(url).hostname
    wait = GAP.get(host, 1.0) - (time.monotonic() - _last_hit.get(host, 0))
    if wait > 0:
        time.sleep(wait)
    for attempt in range(3):
        _last_hit[host] = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                body = r.read().decode()
            break
        except urllib.error.HTTPError as e:
            if e.code in (429, 503) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            if e.code == 404:
                body = "null"
                break
            raise
    c.execute("INSERT OR REPLACE INTO mb_cache VALUES (?,?,?)", (key, body, now_iso()))
    c.commit()
    return json.loads(body)


# ---------- scoring ----------

def fit(v, tracks, titles):
    """How well the played side matches a tracklist: (ok, matched). ok = at least MIN_TRACKS and 60% of the side
    found, in tracklist order, with at most two skipped tracks between them (a loose source can't sneak in)."""
    pos = [i for i in v.positions(tracks, titles) if i is not None]
    if len(pos) < MIN_TRACKS or len(pos) < 0.6 * len(titles):
        return False, len(pos)
    if any(b <= a for a, b in zip(pos, pos[1:])) or sum(b - a - 1 for a, b in zip(pos, pos[1:])) > 2:
        return False, len(pos)
    return True, len(pos)


def _first_artist(v, s):
    return v.norm(re.split(r"\s*(?:&|,|\+|\band\b|\bfeat\.?|\bft\.?|\bwith\b|\bx\b)\s*", v.main_artist(s or ""), maxsplit=1)[0])


# ---------- sources ----------

def _bare(title):
    """Shazam title without its version suffix, for SEARCH queries only: "Dead Souls (Live)" / "Glass - Live" -> the
    plain title. Discogs track search is near-exact, so the suffix returned 0 hits (2026-12-06, a Joy Division live LP).
    Matching is unaffected: fit() already compares norm()ed titles."""
    t = re.sub(r"\s*[\(\[][^\)\]]*[\)\]]", "", title or "")
    return re.sub(r"\s+-\s+.*\b(remaster\w*|version|edit|mono|stereo|live|mix)\b.*$", "", t, flags=re.I).strip() or title


def _dlen(t):
    """Discogs track duration "4:58" / "1:02:03" -> {"len": seconds, "len_src": "discogs"}, or {} when blank."""
    d = (t.get("duration") or "").strip()
    if not re.fullmatch(r"\d+(:\d{1,2}){1,2}", d):
        return {}
    secs = 0
    for part in d.split(":"):
        secs = secs * 60 + int(part)
    return {"len": float(secs), "len_src": "discogs"} if secs else {}


def discogs_lengths(c, rid, _depth=0):
    """[{"title", "len", "len_src"}] for a Discogs release; falls back to its master's main release when the
    pressing lists no durations (common). Titles let the caller match tracks."""
    if not DISCOGS_TOKEN:
        return []
    auth = {"Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    d = _get(c, f"https://api.discogs.com/releases/{rid}", auth) or {}
    out = [{"title": t["title"], **_dlen(t)} for t in d.get("tracklist", []) if t.get("type_") == "track"]
    if not _depth and not any(x.get("len") for x in out) and d.get("master_id"):
        m = _get(c, f"https://api.discogs.com/masters/{d['master_id']}", auth) or {}
        if m.get("main_release") and str(m["main_release"]) != str(rid):
            return discogs_lengths(c, m["main_release"], 1)
    return out


def discogs(v, c, artist, titles, albums, name=None):
    if not DISCOGS_TOKEN:
        return []
    auth = {"Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    base = "https://api.discogs.com/database/search?type=release&format=Vinyl&per_page=10&"
    queries = ([{"artist": artist, "release_title": name}] if name else
               [{"artist": artist, "track": _bare(t)} for t in titles[:2]] + [{"artist": artist, "release_title": a} for a in albums[:1]])
    ids = []
    for q in queries:
        d = _get(c, base + urllib.parse.urlencode(q), auth) or {}
        for r in d.get("results", []):
            if r["id"] not in ids:
                ids.append(r["id"])
    out = []
    for rid in ids[:6]:
        d = _get(c, f"https://api.discogs.com/releases/{rid}", auth)
        if not d:
            continue
        tracks = [{"n": t.get("position") or None, "title": t["title"], **_dlen(t)} for t in d.get("tracklist", []) if t.get("type_") == "track"]
        fmt = " ".join(f.get("name", "") + " " + " ".join(f.get("descriptions", [])) for f in d.get("formats", []))
        img = next((i for i in d.get("images", []) if i.get("type") == "primary"), (d.get("images") or [None])[0])
        out.append({"source": "discogs", "id": str(rid), "title": d.get("title"),
                    "artist": re.sub(r"\s*\(\d+\)$", "", ", ".join(a["name"] for a in d.get("artists", [])) or artist),
                    "year": str(d.get("year") or "") or None, "tracks": tracks, "url": d.get("uri"),
                    "cover_url": img and img.get("uri"), "kind": '7"' if '7"' in fmt else '12"' if '12"' in fmt and "LP" not in fmt else "LP",
                    "rpm": 45 if "45 RPM" in fmt else 33 if "33" in fmt else None,
                    "label": ", ".join(f"{l['name']} {l.get('catno', '')}".strip() for l in d.get("labels", [])[:1])})
    return out


def release(c, rid, artist=""):
    """One Discogs release as a candidate dict (tracks, kind from its formats, cover), or None."""
    d = _get(c, f"https://api.discogs.com/releases/{rid}", {"Authorization": f"Discogs token={DISCOGS_TOKEN}"})
    if not d:
        return None
    tracks = [{"n": t.get("position") or None, "title": t["title"], **_dlen(t)} for t in d.get("tracklist", []) if t.get("type_") == "track"]
    fmt = " ".join(f.get("name", "") + " " + " ".join(f.get("descriptions", [])) for f in d.get("formats", []))
    img = next((i for i in d.get("images", []) if i.get("type") == "primary"), (d.get("images") or [None])[0])
    return {"source": "discogs", "id": str(rid), "title": d.get("title"),
            "artist": re.sub(r"\s*\(\d+\)$", "", ", ".join(a["name"] for a in d.get("artists", [])) or artist),
            "year": str(d.get("year") or "") or None, "tracks": tracks, "url": d.get("uri"),
            "cover_url": img and img.get("uri"), "kind": '7"' if '7"' in fmt else '12"' if '12"' in fmt and "LP" not in fmt else "LP",
            "rpm": 45 if "45 RPM" in fmt else 33 if "33" in fmt else None,
            "label": ", ".join(f"{l['name']} {l.get('catno', '')}".strip() for l in d.get("labels", [])[:1])}


def discogs_release_for(v, c, artist, titles, per_page=50, fetch=6, single=False):
    """The Discogs vinyl release carrying EVERY one of `titles` (both sides of a single, or one song). Each title is
    searched; releases found by every search are tried first (2026-12-13 simulation: the first page for an A side
    is full of pressings with other B sides, so George Benson's single was missed). -> (release | None, apart):
    apart = both titles were found, complete result lists, never on one release = they are two different records
    (Lenny Williams, Problem Solver is the B side of Choosing You, not of Shoo Doo Fu Fu Ooh)."""
    if not DISCOGS_TOKEN:
        return None, False
    auth = {"Authorization": f"Discogs token={DISCOGS_TOKEN}"}
    a0 = _first_artist(v, artist)
    base = f"https://api.discogs.com/database/search?type=release&format=Vinyl&per_page={per_page}&"
    lists, complete = [], True
    for t in titles:
        d = _get(c, base + urllib.parse.urlencode({"artist": v.main_artist(artist), "track": _bare(t)}), auth) or {}
        lists.append([r["id"] for r in d.get("results", [])])
        complete &= (d.get("pagination") or {}).get("items", 0) <= per_page
    common = [i for i in lists[0] if all(i in l for l in lists[1:])]
    order = common + [i for l in lists for i in l if i not in common]
    seen = []
    for rid in order:
        if rid in seen or len(seen) >= fetch:
            continue
        seen.append(rid)
        r = release(c, rid, artist)
        if single and r and (r["kind"] == "LP" or len(r["tracks"]) > 4):
            continue                                # a compilation LP carrying both songs is not the 45
        if r and a0 and a0 in v.norm(r["artist"]) and all(any(v.same(t["title"], x) for t in r["tracks"]) for x in titles):
            return r, False
    apart = len(titles) > 1 and complete and all(lists) and not common
    return None, apart


def apple(v, c, artist, titles, albums, name=None):
    terms = [f"{artist} {name}"] if name else [f"{artist} {a}" for a in albums[:2]] + [artist]
    ids, want = [], _first_artist(v, artist)
    for term in terms:
        d = _get(c, "https://itunes.apple.com/search?" + urllib.parse.urlencode({"term": term, "entity": "album", "limit": 25})) or {}
        for r in d.get("results", []):
            if r.get("collectionId") not in ids and want and want in v.norm(r.get("artistName", "")) and (r.get("trackCount") or 0) >= MIN_TRACKS:
                ids.append(r["collectionId"])
    if not ids:
        return []
    d = _get(c, "https://itunes.apple.com/lookup?" + urllib.parse.urlencode({"id": ",".join(map(str, ids[:12])), "entity": "song"})) or {}
    albums_by, songs = {}, {}
    for r in d.get("results", []):
        if r.get("wrapperType") == "collection":
            albums_by[r["collectionId"]] = r
        elif r.get("wrapperType") == "track":
            songs.setdefault(r["collectionId"], []).append(r)
    out = []
    for cid, a in albums_by.items():
        ss = sorted(songs.get(cid, []), key=lambda s: (s.get("discNumber", 1), s.get("trackNumber", 0)))
        out.append({"source": "apple", "id": str(cid), "title": re.sub(r"\s*[\(\[](Remaster|Deluxe|Expanded)[^\)\]]*[\)\]]", "", a["collectionName"]),
                    "artist": a.get("artistName"), "year": (a.get("releaseDate") or "")[:4] or None,
                    "tracks": [{"n": str(s.get("trackNumber")), "title": s["trackName"],
                                **({"len": round(s["trackTimeMillis"] / 1000, 1), "len_src": "apple"}
                                   if s.get("trackTimeMillis") else {})} for s in ss],
                    "url": a.get("collectionViewUrl"), "cover_url": (a.get("artworkUrl100") or "").replace("100x100bb", "300x300bb") or None,
                    "kind": "LP", "rpm": None, "label": None})
    return out


def _wiki_tracks(text):
    """Tracklists from {{Track listing}} templates: side from the headline ("Side one" -> A)."""
    out = []
    for block in re.findall(r"\{\{\s*[Tt]rack ?listing(.*?)\n\}\}", text, re.S):
        head = re.search(r"\|\s*headline\s*=\s*([^\n|]+)", block)
        m = re.search(r"side\s+(one|two|three|four|a|b|c|d|1|2|3|4)", head.group(1), re.I) if head else None
        side = {"one": "A", "1": "A", "a": "A", "two": "B", "2": "B", "b": "B", "three": "C", "3": "C", "c": "C",
                "four": "D", "4": "D", "d": "D"}.get(m.group(1).lower()) if m else None
        for n, t in re.findall(r"\|\s*title(\d+)\s*=\s*([^\n|]+)", block):
            t = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", t).strip().strip('"')
            out.append({"n": f"{side}{n}" if side else n, "title": t})
    return out


def wikipedia(v, c, artist, titles, albums, name=None):
    q = f'"{artist}" album ' + (f'"{name}"' if name else " ".join(f'"{t}"' for t in titles[:3]))
    d = _get(c, "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
        {"action": "query", "list": "search", "srsearch": q, "srlimit": 4, "format": "json"})) or {}
    out = []
    for hit in d.get("query", {}).get("search", []):
        p = _get(c, "https://en.wikipedia.org/w/api.php?" + urllib.parse.urlencode(
            {"action": "parse", "pageid": hit["pageid"], "prop": "wikitext", "format": "json", "formatversion": 2})) or {}
        text = (p.get("parse") or {}).get("wikitext") or ""
        tracks = _wiki_tracks(text)
        if not tracks:
            continue
        year = re.search(r"\|\s*released\s*=[^\n]*?(\d{4})", text)
        out.append({"source": "wikipedia", "id": str(hit["pageid"]), "title": re.sub(r"\s*\((?:[^)]*album[^)]*)\)$", "", hit["title"]),
                    "artist": artist, "year": year and year.group(1), "tracks": tracks,
                    "url": "https://en.wikipedia.org/?curid=" + str(hit["pageid"]), "cover_url": None, "kind": "LP", "rpm": None, "label": None})
    return out


STAGES = [("discogs", discogs), ("apple", apple), ("wikipedia", wikipedia)]


def cascade(v, c, artist, titles, albums, mb=None, name=None):
    """Best in-order candidate, stopping at the first stage that has one. Returns (best or None, stages tried)."""
    tried = []
    if mb and mb.get("tracks"):
        tried.append("musicbrainz")
        ok, n = fit(v, mb["tracks"], titles)
        if ok:
            return {**mb, "matched": n}, tried
    for stage, fn in STAGES:
        tried.append(stage)
        try:
            cands = fn(v, c, artist, titles, albums, name=name)
        except Exception as e:
            print(f"  ! lookup {stage}: {e}")
            continue
        scored = [(fit(v, x["tracks"], titles), x) for x in cands]
        good = sorted((x | {"matched": n} for (ok, n), x in scored if ok), key=lambda x: -x["matched"])
        if good:
            return good[0], tried
        if name and cands and stage == "discogs":     # you named it and Discogs has that title: trust you
            return cands[0] | {"matched": 0}, tried
    return None, tried


# ---------- the side -> push -> answer loop ----------

def _side_done(c, v, last):
    """A side is finished once a side_over follows it or nothing has played for SESSION_BREAK."""
    t = v.ts(last)
    later = c.execute("SELECT 1 FROM events WHERE kind='side_over' AND ts > ? LIMIT 1", (last,)).fetchone()
    return bool(later) or (dt.datetime.now(t.tzinfo) - t).total_seconds() > v.SESSION_BREAK


def _push(body):
    if not HA_LOOKUP_WEBHOOK:
        print(f"  (no HA_LOOKUP_WEBHOOK) would push: {body}")
        return
    req = urllib.request.Request(HA_LOOKUP_WEBHOOK, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as e:
        print(f"  ! lookup push failed: {e}")


def _ask(lid, artist, titles, best):
    head = ", ".join(titles[:4]) + (f" +{len(titles) - 4} more" if len(titles) > 4 else "")
    if best:
        src = {"musicbrainz": "MusicBrainz", "discogs": "Discogs", "apple": "Apple Music", "wikipedia": "Wikipedia"}[best["source"]]
        extra = " · ".join(x for x in (best.get("year"), best.get("label")) if x)
        msg = (f"{len(titles)} songs: {head}\nBest match: {best['artist']} — {best['title']}"
               f"{' (' + extra + ')' if extra else ''} · {src}, {best['matched']}/{len(titles)} in order")
    else:
        msg = f"{len(titles)} songs: {head}\nNo match anywhere: type the name from the sleeve."
    _push({"event": "lookup", "id": lid, "title": f"💿 Unrecognised record: {artist}", "message": msg,
           "candidate": bool(best), "image": (best or {}).get("cover_url") or "", "tag": f"vinyl-lookup-{lid}",
           "link": (best or {}).get("url") or PAGE_URL})


def confident(v, best, titles, albums):
    """The staged lookup's best fit is solid enough to file without asking (same bar as vinyl.album_handful)."""
    if not best or not best.get("tracks"):
        return False
    distinct = {v.norm(t) for t in titles}
    if best["matched"] < v.HANDFUL or best["matched"] < len(distinct) - (1 if len(distinct) >= 4 else 0):
        return False
    names = [a for a in albums if a]
    return bool(names) and 3 * sum(1 for a in names if v.same(a, best["title"])) >= 2 * len(names)


def _committed_push(lid, artist, title, why, image=""):
    _push({"event": "committed", "id": lid, "title": f"💿 Added to the catalog: {artist}",
           "message": f"{title}\n{why}", "image": image or "", "tag": f"vinyl-lookup-{lid}", "link": PAGE_URL})


def announce(v, c, committed):
    """vinyl.build() auto-confirmed these (key, record): one 'committed' lookup each, pushed with Undo / Guest / Name."""
    c.executescript(SCHEMA)
    for key, r in committed:
        cur = c.execute("""INSERT OR IGNORE INTO lookups (sig, artist, titles, albums, first, last, status, best, tried,
                                                          record_key, created, updated)
                           VALUES (?,?,?, '[]', ?,?, 'committed', ?, 'auto', ?,?,?)""",
                        (f"auto|{key}", r["artist"], json.dumps(r["heard"]), r["first"], r["last"],
                         json.dumps({"source": "auto", "title": r["title"], "artist": r["artist"]}), key,
                         now_iso(), now_iso()))
        c.commit()
        if cur.rowcount:
            print(f"  lookup #{cur.lastrowid}: committed {r['artist']} — {r['title']} ({r['reason']})")
            _committed_push(cur.lastrowid, r["artist"], r["title"], r["reason"])


def scan(v, c, unrecognised):
    """New finished sides -> cascade -> push. Called by sync after build()."""
    c.executescript(SCHEMA)
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=RECENT_HOURS)
    for side in unrecognised:
        if len(side["titles"]) < MIN_TRACKS or v.ts(side["last"]) < cutoff or not _side_done(c, v, side["last"]):
            continue
        sig = f"{v.norm(v.main_artist(side['artist']))}|{side['first']}"
        if c.execute("SELECT 1 FROM lookups WHERE sig=?", (sig,)).fetchone():
            continue
        best, tried = cascade(v, c, side["artist"], side["titles"], side["albums"], mb=side.get("mb"))
        if confident(v, best, side["titles"], side["albums"]):
            try:
                key = _file(v, c, best, side["artist"], side["titles"])
            except Exception as e:
                print(f"  ! auto-file {best['title']}: {e}")
                key = None
            if key:
                cur = c.execute("""INSERT INTO lookups (sig, artist, titles, albums, first, last, status, best, tried,
                                                        record_key, created, updated)
                                   VALUES (?,?,?,?,?,?, 'committed', ?,?,?,?,?)""",
                                (sig, side["artist"], json.dumps(side["titles"]), json.dumps(side["albums"]),
                                 side["first"], side["last"], json.dumps(best), ",".join(tried) + "+auto", key,
                                 now_iso(), now_iso()))
                c.commit()
                why = f"{best['matched']}/{len(side['titles'])} songs in order · {best['source']}"
                print(f"  lookup #{cur.lastrowid}: committed {best['artist']} — {best['title']} ({why})")
                _committed_push(cur.lastrowid, best["artist"], best["title"], why, best.get("cover_url"))
                continue
        cur = c.execute("""INSERT INTO lookups (sig, artist, titles, albums, first, last, status, best, tried, created, updated)
                           VALUES (?,?,?,?,?,?, 'asked', ?,?,?,?)""",
                        (sig, side["artist"], json.dumps(side["titles"]), json.dumps(side["albums"]), side["first"], side["last"],
                         json.dumps(best) if best else None, ",".join(tried), now_iso(), now_iso()))
        c.commit()
        print(f"  lookup #{cur.lastrowid}: {side['artist']} ({len(side['titles'])} songs) -> "
              f"{(best['source'] + ': ' + best['title']) if best else 'no match'} [tried {', '.join(tried)}]")
        _ask(cur.lastrowid, side["artist"], side["titles"], best)


def _file(v, c, cand, artist, titles, visitor=False):
    """Add a candidate (or an as-printed record when cand has only a title) as confirmed + manual. Returns key."""
    if cand.get("source") == "musicbrainz":
        status, desc = v.add_album(c, artist, cand["title"], rgid=cand["id"], force=True)
        key = f"rg:{cand['id']}"
    else:
        key = f"{cand['source']}:{cand['id']}" if cand.get("source") else f"unresolved:{v.norm(artist)}|{v.norm(cand['title'])}"
        tracks = cand.get("tracks") or [{"n": f"A{i + 1}", "title": t} for i, t in enumerate(titles)]
        c.execute("""INSERT INTO records (key, kind, artist, title, year, rgid, release_id, status, confirmed_by, tracks, manual, rpm)
                     VALUES (?,?,?,?,?, NULL, NULL, 'confirmed', 'manual', ?, 1, ?)
                     ON CONFLICT(key) DO UPDATE SET status='confirmed', confirmed_by='manual'""",
                  (key, cand.get("kind") or "LP", cand.get("artist") or artist, cand["title"], cand.get("year"),
                   json.dumps(tracks), cand.get("rpm")))
        if cand.get("cover_url"):
            try:
                hdr = {"User-Agent": UA}
                if cand["source"] == "discogs" and DISCOGS_TOKEN:
                    hdr["Authorization"] = f"Discogs token={DISCOGS_TOKEN}"
                with urllib.request.urlopen(urllib.request.Request(cand["cover_url"], headers=hdr), timeout=30) as r:
                    data = r.read()
                path = v.local_cover(key)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            except Exception as e:
                print(f"  ! cover for {key}: {e}")
    if visitor:
        c.execute("UPDATE records SET visitor=1 WHERE key=?", (key,))
    c.commit()
    return key


def apply_answers(v, c):
    """Answers written by answer.py -> file / decline. Called by sync before build() so filed records get credited."""
    c.executescript(SCHEMA)
    for row in c.execute("SELECT * FROM lookups WHERE status='answered'").fetchall():
        ans = json.loads(row["answer"] or "{}")
        action, text = ans.get("action"), (ans.get("text") or "").strip()
        titles, albums = json.loads(row["titles"]), json.loads(row["albums"] or "[]")
        best = json.loads(row["best"]) if row["best"] else None
        status, key, note = "declined", None, None
        if row["sig"].startswith("auto|") or (row["tried"] or "").endswith("+auto"):   # reply to an "Added" push
            _committed_answer(v, c, row, action, text, titles, albums)
            continue
        if row["sig"].startswith("test|"):            # `vinyl lookup-test`: prove the round trip, never file anything
            c.execute("UPDATE lookups SET status='test-ok', updated=? WHERE id=?", (now_iso(), row["id"]))
            c.commit()
            print(f"  lookup #{row['id']} (test): reply {action!r} {text!r} received")
            _push({"event": "filed", "id": row["id"], "title": "💿 Test reply received",
                   "message": f"You chose: {action}" + (f" — “{text}”" if text else "") + ". Nothing was filed.",
                   "tag": f"vinyl-lookup-{row['id']}"})
            continue
        try:
            if action == "yes" and best:
                key, status = _file(v, c, best, row["artist"], titles), "filed"
            elif action == "name" and text:
                named, _ = cascade(v, c, row["artist"], titles, albums, name=text)
                mb_rg = None if named else v.find_album(c, row["artist"], text)
                cand = named or ({"source": "musicbrainz", "id": mb_rg["id"], "title": mb_rg["title"]} if mb_rg else {"title": text})
                key, status = _file(v, c, cand, row["artist"], titles), "filed"
            elif action == "guest":
                cand = best or {"title": (albums[0] if albums else f"{row['artist']} (guest's record)")}
                key, status = _file(v, c, cand, row["artist"], titles, visitor=True), "guest"
        except Exception as e:
            status, note = "failed", str(e)
            print(f"  ! lookup #{row['id']} {action}: {e}")
        c.execute("UPDATE lookups SET status=?, record_key=?, updated=? WHERE id=?", (status, key, now_iso(), row["id"]))
        c.commit()
        if key:
            r = c.execute("SELECT artist, title FROM records WHERE key=?", (key,)).fetchone()
            print(f"  lookup #{row['id']}: {status} {r['artist']} — {r['title']} [{key}]")
            _push({"event": "filed", "id": row["id"], "title": "💿 Guest's record noted" if status == "guest" else "💿 Added to the catalog",
                   "message": f"{r['artist']} — {r['title']}", "tag": f"vinyl-lookup-{row['id']}"})
        elif status == "failed":
            _push({"event": "filed", "id": row["id"], "title": "💿 Couldn't file that record", "message": note[:200],
                   "tag": f"vinyl-lookup-{row['id']}"})


def _committed_answer(v, c, row, action, text, titles, albums):
    """Undo / Guest / right name for a record that was committed without asking."""
    old = row["record_key"]
    r = c.execute("SELECT artist, title FROM records WHERE key=?", (old,)).fetchone()
    what = f"{r['artist']} — {r['title']}" if r else old
    status, msg, title = "kept", what, "💿 Kept"
    try:
        if action == "undo":
            c.execute("UPDATE records SET status='rejected', confirmed_by='manual' WHERE key=?", (old,))
            status, title = "undone", "💿 Removed from the catalog"
        elif action == "guest":
            c.execute("UPDATE records SET visitor=1 WHERE key=?", (old,))
            status, title = "guest", "💿 Guest's record noted"
        elif action == "name" and text:
            named, _ = cascade(v, c, row["artist"], titles, albums, name=text)
            mb_rg = None if named else v.find_album(c, row["artist"], text)
            cand = named or ({"source": "musicbrainz", "id": mb_rg["id"], "title": mb_rg["title"]} if mb_rg else {"title": text})
            new = _file(v, c, cand, row["artist"], titles)
            if new != old:
                c.execute("UPDATE records SET status='rejected', confirmed_by='manual' WHERE key=?", (old,))
            n = c.execute("SELECT artist, title FROM records WHERE key=?", (new,)).fetchone()
            status, title, msg = "renamed", "💿 Filed under the right name", f"{n['artist']} — {n['title']} (not {what})"
            c.execute("UPDATE lookups SET record_key=? WHERE id=?", (new, row["id"]))
    except Exception as e:
        status, title, msg = "failed", "💿 Couldn't change that record", str(e)[:200]
        print(f"  ! lookup #{row['id']} {action}: {e}")
    c.execute("UPDATE lookups SET status=?, updated=? WHERE id=?", (status, now_iso(), row["id"]))
    c.commit()
    print(f"  lookup #{row['id']}: {status} {msg}")
    _push({"event": "filed", "id": row["id"], "title": title, "message": msg, "tag": f"vinyl-lookup-{row['id']}"})


def test(v, c):
    """`vinyl lookup-test`: send a clearly marked test question; any reply is echoed back and nothing is filed."""
    c.executescript(SCHEMA)
    best = {"source": "discogs", "id": "0", "title": "Test Record", "artist": "Test", "year": None, "label": None,
            "matched": 3, "url": PAGE_URL, "cover_url": None}
    cur = c.execute("""INSERT INTO lookups (sig, artist, titles, albums, status, best, tried, created, updated)
                       VALUES (?, 'TEST', ?, '[]', 'asked', ?, 'test', ?, ?)""",
                    (f"test|{now_iso()}", json.dumps(["Song one", "Song two", "Song three"]), json.dumps(best), now_iso(), now_iso()))
    c.commit()
    _push({"event": "lookup", "id": cur.lastrowid, "title": "💿 TEST: unrecognised record question",
           "message": "Setup test. Pick any button, or type something. Nothing will be filed.",
           "candidate": True, "image": "", "tag": f"vinyl-lookup-{cur.lastrowid}", "link": PAGE_URL})
    print(f"test question #{cur.lastrowid} sent")
