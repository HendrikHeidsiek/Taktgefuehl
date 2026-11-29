"""Builds playlists that mix phases by percentage, with a share of new songs, and pushes them to YTM."""
import json
import math
import random
import time
from collections import defaultdict

import numpy as np

from . import ai, db, history, phases, sound, ytm

DAY = 86400
MAX_PER_ARTIST = 3
RADIO_SEEDS = 5
CANDIDATE_FACTOR = 3  # radio songs collected per new song wanted, before checking the fit
TEMPERATURE = 0.8  # randomness when picking known songs; 0 = always the top-scored ones
MAX_SEEDS = 20
SEED_POOL = 4  # mixes built around songs: the closest known songs considered per song wanted
SIMILARITY_WEIGHT = 6  # ...and how much closeness counts against the play score when picking among them


def save_mix(name: str, weights: dict[int, float], length: int = 50, novelty: float = 0.2,
             max_minutes: int = 15, refresh_days: int = 7, seeds: list[str] | None = None) -> None:
    """max_minutes: longest song the mix takes, 0 = no limit. refresh_days: renewal interval, 0 = by hand.
    seeds: songs the mix is built around instead of phases (weights are then ignored)."""
    db.write("INSERT INTO mixes(name, weights, length, novelty, max_minutes, refresh_days, seeds) "
             "VALUES(?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET weights = excluded.weights, "
             "length = excluded.length, novelty = excluded.novelty, max_minutes = excluded.max_minutes, "
             "refresh_days = excluded.refresh_days, seeds = excluded.seeds",
             (name, json.dumps({str(k): v for k, v in (weights if not seeds else {}).items()}), length, novelty,
              max_minutes, refresh_days, json.dumps(list(seeds)) if seeds else None))


def seeds_of(mix) -> list[str]:
    """The songs a mix is built around; empty for a mix of phases."""
    return json.loads(mix["seeds"]) if mix["seeds"] else []


SLACK = 6 * 3600  # the daily run starts at slightly different times; a mix built yesterday evening counts as a day old


def next_refresh(mix) -> int | None:
    """When the daily run renews the mix next; None = only by hand, 0 = at the next run."""
    if not mix["refresh_days"]:
        return None
    if not mix["built_at"]:
        return 0
    return mix["built_at"] + mix["refresh_days"] * DAY - SLACK


def due(mix, now: int | None = None) -> bool:
    at = next_refresh(mix)
    return at is not None and at <= (now or int(time.time()))


def parse_weights(spec: str) -> dict[int, float]:
    """"Hip-Hop=30,EDM=70" (names, name prefixes or ids) -> {cluster_id: 0.3, ...}."""
    raw: dict[int, float] = {}
    for part in spec.split(","):
        ref, _, value = part.rpartition("=")
        cid = phases.resolve(ref.strip())
        if cid is None:
            raise ValueError(f"Unbekannte oder mehrdeutige Phase: {ref.strip()!r}")
        raw[cid] = raw.get(cid, 0) + float(value)
    total = sum(raw.values())
    if total <= 0:
        raise ValueError("Die Anteile müssen zusammen mehr als 0 ergeben.")
    return {k: v / total for k, v in raw.items()}


def split(total: int, weights: dict[int, float]) -> dict[int, int]:
    """Largest-remainder rounding, so the counts add up to total."""
    exact = {k: total * w for k, w in weights.items()}
    counts = {k: math.floor(v) for k, v in exact.items()}
    for k in sorted(exact, key=lambda k: exact[k] - counts[k], reverse=True)[:total - sum(counts.values())]:
        counts[k] += 1
    return counts


def known_tracks(cluster_id: int | None, now: int, max_seconds: int | None = None) -> list[dict]:
    """Songs of the phase (all played or liked songs with None) with a score; max_seconds leaves out
    longer ones (unknown length counts as fine).
    The score counts only plays you chose yourself, so a song doesn't climb by being in the mixes; plays
    from the mixes still count as recently played. A song only heard in a mix comes back once you like it."""
    phase = ("JOIN cluster_tracks ct ON ct.video_id = t.video_id AND ct.cluster_id = ? "
             if cluster_id is not None else "")
    rows = db.query(
        "SELECT t.video_id, t.artist, t.liked, COUNT(CASE WHEN p.via IS NULL THEN p.id END) AS plays, "
        "MAX(p.at) AS last_at, COUNT(CASE WHEN p.via IS NULL AND p.at >= ? THEN p.id END) AS plays_90d "
        f"FROM tracks t {phase}"
        "LEFT JOIN plays p ON p.video_id = t.video_id WHERE t.duration IS NULL OR t.duration <= ? "
        "GROUP BY t.video_id HAVING plays > 0 OR t.liked = 1",
        (now - 90 * DAY, *([cluster_id] if cluster_id is not None else []), max_seconds or 1 << 40))
    out = []
    for r in rows:
        score = math.log1p(r["plays"]) + 0.5 * math.log1p(r["plays_90d"]) + 1.5 * r["liked"]
        if r["last_at"] and now - r["last_at"] < 2 * DAY:
            score -= 2
        elif r["last_at"] and now - r["last_at"] < 7 * DAY:
            score -= 0.7
        out.append({"video_id": r["video_id"], "artist": (r["artist"] or "").lower(), "score": score})
    return out


def pick_known(pool: list[dict], n: int, rng: random.Random, exclude: set[str]) -> list[dict]:
    """Weighted random pick (Gumbel trick) with at most MAX_PER_ARTIST songs per artist."""
    keyed = sorted(pool, key=lambda t: -(t["score"] - TEMPERATURE * math.log(-math.log(rng.random() or 1e-12))))
    picked, per_artist = [], defaultdict(int)
    for t in keyed:
        if len(picked) == n:
            break
        if t["video_id"] in exclude or per_artist[t["artist"]] >= MAX_PER_ARTIST:
            continue
        picked.append(t)
        per_artist[t["artist"]] += 1
    return picked


def _artist_fits(artist: str, cluster_id: int, by_track: dict[str, int]) -> bool:
    """Fallback without song tags: reject only artists whose known songs all sit in other phases."""
    clusters = {by_track[r["video_id"]] for r in db.query(
        "SELECT video_id FROM tracks WHERE artist = ? COLLATE NOCASE", (artist,)) if r["video_id"] in by_track}
    return not clusters or cluster_id in clusters


def find_new(yt, cluster_id: int | None, seeds: list[str], n: int, exclude: set[str], claude=None,
             listen=None, max_seconds: int | None = None, fits=None) -> list[dict]:
    """Unheard songs from the YTM radio of the seeds that fit the phase.

    Each candidate is judged as a song: its AI tags and, with listen, its sound fingerprint (fetched on
    demand, one after the other, until enough fit) must be closest to this phase's centre. One loved song
    of an artist does not make the rest of the artist welcome. Without either, an artist rule stands in.
    listen(video_id) analyses a song and stores its fingerprint (sound.analyze_many).
    fits(video_id, artist, tags, vec) replaces the phase check (mixes built around songs); tags is None
    when the AI did not judge the song, vec None without a fingerprint.
    """
    if n <= 0 or not seeds:
        return []
    heard = {r["video_id"] for r in db.query("SELECT DISTINCT video_id FROM plays")}
    candidates, per_artist = {}, defaultdict(int)
    for seed in seeds[:RADIO_SEEDS]:
        try:
            radio = yt.get_watch_playlist(videoId=seed, radio=True, limit=40).get("tracks", [])
        except Exception:
            continue
        for t in radio:
            vid = t.get("videoId")
            artist = ((t.get("artists") or [{}])[0].get("name") or "").lower()
            if not vid or vid in heard or vid in exclude or vid in candidates or per_artist[artist] >= 2:
                continue
            if max_seconds and (db.seconds(t.get("length")) or 0) > max_seconds:
                continue
            candidates[vid] = t
            per_artist[artist] += 1
        if len(candidates) >= n * CANDIDATE_FACTOR:
            break
    if not candidates:
        return []
    db.write_many([db.track_statement(t) for t in candidates.values()])
    tags = {}
    if claude:
        items = [(vid, (t.get("artists") or [{}])[0].get("name"), t.get("title") or "?") for vid, t in candidates.items()]
        tags = ai.tag_tracks(claude, items, log=lambda m: None, purpose="Mix: neue Songs prüfen")
        db.write_many([("UPDATE tracks SET tags = ? WHERE video_id = ?", (json.dumps(tags.get(vid, {})), vid))
                       for vid in candidates])
    by_track = phases.track_cluster() if fits is None else {}
    known = sound.vectors(list(candidates))
    found = []
    for vid, t in candidates.items():
        artist = ((t.get("artists") or [{}])[0].get("name") or "").lower()
        vec = known.get(vid)
        if vec is None and listen:
            listen(vid)
            vec = sound.vectors([vid]).get(vid)
        if fits is not None:
            ok = fits(vid, artist, tags.get(vid), vec)
        elif vid in tags or vec is not None:
            best, sim = phases.best_cluster(tags.get(vid, {}), vec)
            ok = best == cluster_id and sim >= phases.FIT_SIMILARITY
        else:
            ok = _artist_fits(artist, cluster_id, by_track)
        if ok:
            found.append({"video_id": vid, "artist": artist, "new": True})
            if len(found) == n:
                break
    return found


def interleave(per_cluster: dict[int, list[dict]], weights: dict[int, float]) -> list[dict]:
    """Spreads the phases evenly over the playlist instead of block by block."""
    queues = {k: list(v) for k, v in per_cluster.items() if v}
    placed: dict[int, int] = defaultdict(int)
    out = []
    while queues:
        k = max(queues, key=lambda c: weights[c] * (len(out) + 1) - placed[c])
        out.append(queues[k].pop(0))
        placed[k] += 1
        if not queues[k]:
            del queues[k]
    return out


def _spread_new(known: list[dict], new: list[dict]) -> list[dict]:
    """Puts new songs between known ones at even distances, starting with a known song."""
    if not new:
        return known
    out, step = [], (len(known) + len(new)) / len(new)
    slots = {int(step * (i + 0.5)) for i in range(len(new))}
    ki, ni = iter(known), iter(new)
    for pos in range(len(known) + len(new)):
        item = next(ni, None) if pos in slots else next(ki, None)
        if item is None:
            item = next(ki, None) or next(ni, None)
        if item:
            out.append(item)
    return out


def build(name: str, yt=None, now: int | None = None, rng: random.Random | None = None, claude=None,
          listen=None) -> dict:
    """Builds the mix. Without yt, no new songs (radio needs YouTube Music); claude and listen
    (see find_new) check whether they fit."""
    now = now or int(time.time())
    rng = rng or random.Random()
    mix = db.one("SELECT * FROM mixes WHERE name = ?", (name,))
    if not mix:
        raise ValueError(f"Mix {name!r} gibt es nicht.")
    if mix["seeds"]:
        return build_seeded(mix, yt, now, rng, claude, listen)
    weights = {int(k): v for k, v in json.loads(mix["weights"]).items()}
    counts = split(mix["length"], weights)
    max_seconds = mix["max_minutes"] * 60 or None
    used: set[str] = set()
    per_cluster: dict[int, list[dict]] = {}
    short = {}
    for cid, n in counts.items():
        n_new = round(n * mix["novelty"]) if yt else 0
        pool = known_tracks(cid, now, max_seconds)
        known = pick_known(pool, n - n_new, rng, used)
        used |= {t["video_id"] for t in known}
        new = find_new(yt, cid, [t["video_id"] for t in known], n_new, used, claude, listen, max_seconds) if yt else []
        used |= {t["video_id"] for t in new}
        if len(known) + len(new) < n:
            extra = pick_known(pool, n - len(known) - len(new), rng, used)
            known += extra
            used |= {t["video_id"] for t in extra}
        if len(known) + len(new) < n:
            short[cid] = n - len(known) - len(new)
        per_cluster[cid] = _spread_new(known, new)
    ordered = interleave(per_cluster, weights)
    return {"name": mix["name"], "video_ids": [t["video_id"] for t in ordered],
            "new": sum(1 for t in ordered if t.get("new")), "short": short, "weights": weights}


# ---------------------------------------------------------------- mixes built around chosen songs

def features(tags: dict[str, float] | None, vec: np.ndarray | None) -> tuple[dict[str, float], np.ndarray | None]:
    """A song as unit tag vector (with umbrella genres, like the phases) and unit sound fingerprint."""
    t = phases.expand(tags) if tags else {}
    norm = math.sqrt(sum(v * v for v in t.values())) or 1
    return {k: v / norm for k, v in t.items()}, (vec / (np.linalg.norm(vec) or 1) if vec is not None else None)


def similarity(a, b) -> float | None:
    """Cosine similarity of two songs (features()), sound and tags weighted like the phases; None when the
    two have nothing in common to compare."""
    parts = []
    if a[0] and b[0]:
        small, big = sorted((a[0], b[0]), key=len)
        parts.append((phases.TAG_WEIGHT ** 2, sum(v * big.get(k, 0) for k, v in small.items())))
    if a[1] is not None and b[1] is not None:
        parts.append((phases.SOUND_WEIGHT ** 2, float(a[1] @ b[1])))
    if not parts:
        return None
    return sum(w * x for w, x in parts) / sum(w for w, _ in parts)


def _seed_similarity(f, artist: str, seed_f, seed_artist: str) -> float | None:
    """How close a song is to a seed. Without tags and sound on one side, only the seed's own artist counts."""
    sim = similarity(f, seed_f)
    if sim is None and artist and artist == seed_artist:
        return 0.5
    return sim


def build_seeded(mix, yt=None, now: int | None = None, rng: random.Random | None = None, claude=None,
                 listen=None) -> dict:
    """A mix around the songs you picked: the picked songs themselves, then for each of them the songs
    you know that are closest to it (sound and tags, like the phases), and new songs from its radio that
    are at least as close as those. Each picked song gets an equal share, so two different songs give
    a mix of both instead of something in between."""
    now = now or int(time.time())
    rng = rng or random.Random()
    rows = {r["video_id"]: r for r in db.query(
        f"SELECT video_id, artist FROM tracks WHERE video_id IN ({','.join('?' * len(seeds_of(mix)))})",
        seeds_of(mix))}
    seeds = [s for s in seeds_of(mix) if s in rows]
    if not seeds:
        raise ValueError(f"Die Songs, um die der Mix „{mix['name']}“ gebaut ist, gibt es nicht mehr.")
    tags, sounds = phases.track_tags(), sound.vectors()
    seed_features = {s: features(tags.get(s), sounds.get(s)) for s in seeds}
    seed_artists = {s: (rows[s]["artist"] or "").lower() for s in seeds}
    max_seconds = mix["max_minutes"] * 60 or None

    # Each seed ranks all known songs by closeness to itself; a song goes to whichever seed picks it first.
    near: dict[str, list[dict]] = defaultdict(list)
    for t in known_tracks(None, now, max_seconds):
        if t["video_id"] in seed_features:
            continue
        f = features(tags.get(t["video_id"]), sounds.get(t["video_id"]))
        for s in seeds:
            sim = _seed_similarity(f, t["artist"], seed_features[s], seed_artists[s])
            if sim is not None:
                near[s].append({**t, "sim": sim, "score": SIMILARITY_WEIGHT * sim + 0.5 * t["score"]})

    counts = split(max(0, mix["length"] - len(seeds)), {s: 1 / len(seeds) for s in seeds})
    used: set[str] = set(seeds)
    per_seed: dict[str, list[dict]] = {}
    short = {}
    for s in seeds:
        n = counts[s]
        ranked = sorted(near[s], key=lambda t: -t["sim"])
        # The closest songs, at least as close as a new song must be to a phase; when there are too few,
        # the next closest ones that still share something.
        pool = [t for t in ranked if t["sim"] >= phases.FIT_SIMILARITY][:max(SEED_POOL * n, 20)]
        if len(pool) < n:
            pool = [t for t in ranked if t["sim"] > 0][:n]
        n_new = round(n * mix["novelty"]) if yt else 0
        known = pick_known(pool, n - n_new, rng, used)
        used |= {t["video_id"] for t in known}
        new = []
        if yt and n_new:
            # New songs must come at least as close to this seed as the known songs picked for it. One
            # with neither tags nor sound is taken on the radio's word, like in the mixes of phases.
            bar = max(phases.FIT_SIMILARITY, min((t["sim"] for t in known), default=phases.FIT_SIMILARITY))

            def fits(vid, artist, song_tags, vec, s=s, bar=bar):
                if song_tags is None:  # not judged by the AI: the artist's tags stand in, like for the phases
                    row = db.one("SELECT tags FROM artists WHERE name = ?", (artist,))
                    song_tags = json.loads(row["tags"]) if row else None
                f = features(song_tags, vec)
                sim = _seed_similarity(f, artist, seed_features[s], seed_artists[s])
                return True if sim is None else sim >= bar

            new = find_new(yt, None, [s] + [t["video_id"] for t in known], n_new, used, claude, listen,
                           max_seconds, fits=fits)
            used |= {t["video_id"] for t in new}
        if len(known) + len(new) < n:
            extra = pick_known(pool, n - len(known) - len(new), rng, used)
            known += extra
            used |= {t["video_id"] for t in extra}
        if len(known) + len(new) < n:
            short[s] = n - len(known) - len(new)
        per_seed[s] = [{"video_id": s}] + _spread_new(known, new)
    ordered = interleave(per_seed, {s: 1 / len(seeds) for s in seeds})
    return {"name": mix["name"], "video_ids": [t["video_id"] for t in ordered],
            "new": sum(1 for t in ordered if t.get("new")), "short": short, "weights": {}, "seeds": seeds}


def _description(mix, result: dict) -> str:
    if result.get("seeds"):
        rows = {r["video_id"]: r for r in db.query(
            f"SELECT video_id, title, artist FROM tracks WHERE video_id IN ({','.join('?' * len(result['seeds']))})",
            result["seeds"])}
        names = [f"„{rows[s]['title']}“" + (f" von {rows[s]['artist']}" if rows[s]["artist"] else "")
                 for s in result["seeds"][:3] if s in rows]
        more = len(result["seeds"]) - len(names)
        return "Ähnlich wie " + ", ".join(names) + (f" und {more} weiteren" if more > 0 else "")
    names = {r["id"]: r["name"] for r in db.query("SELECT id, name FROM clusters")}
    return ", ".join(f"{round(w * 100)} % {names.get(cid, cid)}" for cid, w in result["weights"].items())


def push(yt, result: dict, now: int | None = None) -> str:
    now = now or int(time.time())
    mix = db.one("SELECT * FROM mixes WHERE name = ?", (result["name"],))
    description = f"{_description(mix, result)}. Automatisch erstellt am {time.strftime('%d.%m.%Y', time.localtime(now))}."
    try:
        playlist_id = ytm.call(yt, ytm.replace_playlist, yt, mix["playlist_id"], f"Taktgefühl: {mix['name']}",
                               description, result["video_ids"])
    except ytm.SessionExpired:
        raise
    except Exception as e:
        if "401" in str(e):  # still signed in for reading, but writing is refused
            raise RuntimeError("YouTube Music lässt das Schreiben der Playlist nicht zu (401), obwohl Lesen noch "
                               "geht. Bitte YouTube Music neu verbinden, am besten aus einem privaten Fenster.") from e
        raise
    db.write("UPDATE mixes SET playlist_id = ?, built_at = ? WHERE name = ?", (playlist_id, now, mix["name"]))
    history.record_push(mix["name"], result["video_ids"], now)
    return playlist_id


def song_list(ids: list[str]) -> list[dict]:
    rows = {r["video_id"]: r for r in db.query(
        f"SELECT video_id, title, artist FROM tracks WHERE video_id IN ({','.join('?' * len(ids))})", ids)} if ids else {}
    new = {t for t in ids if not db.one("SELECT 1 FROM plays WHERE video_id = ?", (t,))
           and not db.one("SELECT 1 FROM tracks WHERE video_id = ? AND liked = 1", (t,))}
    return [{"video_id": v, "title": rows[v]["title"] if v in rows else v,
             "artist": rows[v]["artist"] if v in rows else None, "new": v in new} for v in ids]


def save_result(result: dict, pushed: bool) -> None:
    """Keeps the songs of the last build, which the app shows (GET /api/mixes/{name}/result)."""
    db.set_state(f"mix_result:{result['name']}", {
        "at": int(time.time()), "pushed": pushed, "songs": song_list(result["video_ids"]),
        "short": {str(k): v for k, v in result["short"].items()}})
