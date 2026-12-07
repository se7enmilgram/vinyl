"""Genres for the catalog: ONE main genre per record from Discogs' fixed top-level list (consistent, small), plus
Discogs styles as finer tags. User's choice 2026-12-06: few fixed genres from an external source.

Order (first that answers wins):
  1. Discogs release itself (discogs:<id> records)
  2. Discogs master search by artist + album title (validated: same artist, same title)
  3. Discogs vinyl release search, same validation (singles often have no master)
  4. MusicBrainz release-group genres (community votes), mapped onto the Discogs list
  5. Discogs: the artist's most common genre across their masters ("discogs-artist", weakest)
`vinyl genre ID "Funk / Soul"` overrides by hand (genre_src = manual; never overwritten).
Network is paced (PACE s between uncached requests); responses are cached in mb_cache.
"""
import collections, json, re, time, urllib.parse

CATEGORIES = ["Blues", "Brass & Military", "Children's", "Classical", "Electronic", "Folk, World, & Country",
              "Funk / Soul", "Hip Hop", "Jazz", "Latin", "Non-Music", "Pop", "Reggae", "Rock", "Stage & Screen"]
RECHECK_DAYS = 30          # a record nothing could place is retried this often (sources change)

# MusicBrainz genre name -> Discogs category: first matching rule wins, so specific before generic
# ("pop rock" is Rock, "synth-pop" is Electronic, plain "pop" is Pop).
MB_RULES = [
    (r"hip hop|hip-hop|\brap\b|boom bap|trap\b|g-funk|grime|drill", "Hip Hop"),
    (r"house|techno|trance|electro|edm|dubstep|drum and bass|jungle|breakbeat|ambient|idm|synth|downtempo|"
     r"trip hop|electronic|industrial|hardcore techno|garage", "Electronic"),
    (r"reggae|\bska\b|rocksteady|\bdub\b|dancehall", "Reggae"),
    (r"disco|funk|soul|r&b|rhythm and blues|motown|gospel|new jack|quiet storm|boogie", "Funk / Soul"),
    (r"jazz|bebop|swing|big band|bossa nova|fusion", "Jazz"),
    (r"blues", "Blues"),
    (r"country|folk|bluegrass|americana|bakersfield|honky|western|celtic|world|cajun|zydeco|polka", "Folk, World, & Country"),
    (r"latin|salsa|samba|cumbia|tango|mambo|bolero|reggaeton|mariachi|norte", "Latin"),
    (r"classical|baroque|opera|orchestral|chamber|romantic|symphon|choral", "Classical"),
    (r"soundtrack|musical|show tune|score|stage", "Stage & Screen"),
    (r"children", "Children's"),
    (r"comedy|spoken word|audiobook|field recording", "Non-Music"),
    (r"march|military|brass band", "Brass & Military"),
    (r"rock|punk|metal|grunge|new wave|shoegaze|indie|emo|psychedel|rockabilly|surf|garage rock|post-punk", "Rock"),
    (r"pop|easy listening|vocal|lounge|exotica|schlager|chanson|yacht", "Pop"),
]


def mb_category(name):
    n = (name or "").lower()
    return next((cat for rx, cat in MB_RULES if re.search(rx, n)), None)


def _auth(lookup):
    return {"Authorization": f"Discogs token={lookup.DISCOGS_TOKEN}"} if lookup.DISCOGS_TOKEN else None


def _title_part(v, title):
    """Album title to search with: a 7"'s "A / B" -> "A"; version suffixes dropped."""
    import lookup
    return lookup._bare((title or "").split(" / ")[0]).strip()


def _fits(v, res, artist, title):
    """Does a Discogs search hit ("Artist - Title") belong to this record?"""
    full = res.get("title") or ""
    a, _, t = full.partition(" - ")
    a = re.sub(r"\s*\(\d+\)$", "", a)          # Discogs disambiguation "(2)"
    want_a = v.norm(v.main_artist(artist))
    return (want_a and (want_a in v.norm(a) or v.norm(a) in v.norm(artist))
            and (v.same(t, title) or v.norm(title) in v.norm(t) or v.norm(t) in v.norm(title)))


def _discogs_search(v, c, lookup, artist, title, kind):
    auth = _auth(lookup)
    if not auth:
        return None
    q = {"artist": v.main_artist(artist), "release_title": _title_part(v, title), "type": kind, "per_page": 10}
    if kind == "release":
        q["format"] = "Vinyl"
    d = lookup._get(c, "https://api.discogs.com/database/search?" + urllib.parse.urlencode(q), auth) or {}
    for res in d.get("results", []):
        if res.get("genre") and _fits(v, res, artist, _title_part(v, title)):
            return res.get("genre"), res.get("style") or [], f"discogs-{kind}"
    return None


def _discogs_release(v, c, lookup, rid):
    auth = _auth(lookup)
    d = lookup._get(c, f"https://api.discogs.com/releases/{rid}", auth) if auth else None
    if d and d.get("genres"):
        return d["genres"], d.get("styles") or [], "discogs"
    return None


def _musicbrainz(v, c, rgid):
    d = v.mb(c, f"release-group/{rgid}", inc="genres")
    votes = collections.Counter()
    for g in d.get("genres", []):
        cat = mb_category(g["name"])
        if cat:
            votes[cat] += g.get("count", 1)
    if not votes:
        return None
    return [cat for cat, _ in votes.most_common()], [], "musicbrainz"


def _discogs_artist(v, c, lookup, artist):
    auth = _auth(lookup)
    if not auth:
        return None
    q = {"artist": v.main_artist(artist), "type": "master", "per_page": 50}
    d = lookup._get(c, "https://api.discogs.com/database/search?" + urllib.parse.urlencode(q), auth) or {}
    want = v.norm(v.main_artist(artist))
    votes = collections.Counter()
    for res in d.get("results", []):
        a = re.sub(r"\s*\(\d+\)$", "", (res.get("title") or "").partition(" - ")[0])
        if want and want in v.norm(a):
            for g in (res.get("genre") or [])[:1]:
                votes[g] += 1
    if not votes:
        return None
    return [g for g, _ in votes.most_common()], [], "discogs-artist"


def find(v, c, r):
    """(genres in order, styles, source) for a records row, or None."""
    import lookup
    artist, title, key = r["artist"], r["title"], r["key"]
    steps = []
    if key.startswith("discogs:"):
        steps.append(lambda: _discogs_release(v, c, lookup, key.split(":", 1)[1]))
    steps += [lambda: _discogs_search(v, c, lookup, artist, title, "master"),
              lambda: _discogs_search(v, c, lookup, artist, title, "release")]
    if r["rgid"]:
        steps.append(lambda: _musicbrainz(v, c, r["rgid"]))
    steps.append(lambda: _discogs_artist(v, c, lookup, artist))
    for step in steps:
        try:
            got = step()
        except Exception as e:
            print(f"  ! genre lookup ({artist} — {title}): {e}")
            got = None
        if got:
            genres = [g for g in got[0] if g in CATEGORIES] or None
            if genres:
                return genres, got[1], got[2]
    return None


def assign(v, c, r, dry=False):
    got = find(v, c, r)
    now = v.dt.datetime.now(v.TZ).isoformat(timespec="seconds")
    if not dry:
        if got:
            genres, styles, src = got
            c.execute("UPDATE records SET genre=?, genres=?, styles=?, genre_src=?, genre_checked=? WHERE id=?",
                      (genres[0], json.dumps(genres), json.dumps(styles), src, now, r["id"]))
        else:
            c.execute("UPDATE records SET genre_checked=? WHERE id=?", (now, r["id"]))
        c.commit()
    return got


def todo(c, force=False):
    cutoff = time.time() - RECHECK_DAYS * 86400
    rows = c.execute("SELECT * FROM records WHERE status='confirmed' AND COALESCE(genre_src, '') != 'manual'"
                     + ("" if force else " AND genre IS NULL") + " ORDER BY id").fetchall()
    out = []
    for r in rows:
        if not force and r["genre_checked"]:
            try:
                if v_ts(r["genre_checked"]) > cutoff:
                    continue
            except ValueError:
                pass
        out.append(r)
    return out


def v_ts(s):
    import datetime as dt
    return dt.datetime.fromisoformat(s).timestamp()


def fill(v, c, limit=None, pace=3.0, force=False, dry=False, verbose=True):
    """Assign genres to records that lack one. pace = min seconds between uncached Discogs/MB requests."""
    import lookup
    lookup.GAP["api.discogs.com"] = max(lookup.GAP.get("api.discogs.com", 1.0), pace)
    v.MB_GAP[0] = max(v.MB_GAP[0], pace)
    rows = todo(c, force)[:limit] if limit else todo(c, force)
    n = 0
    for r in rows:
        got = assign(v, c, r, dry)
        if got:
            n += 1
        if verbose:
            print(f"{r['id']:4} {r['artist']} — {r['title']}: " +
                  (f"{got[0][0]}" + (f" (+{', '.join(got[0][1:])})" if got[0][1:] else "") +
                   (f" · {', '.join(got[1][:4])}" if got[1] else "") + f"  [{got[2]}]" if got else "—"), flush=True)
    return n, len(rows)
