import os
import sys
import time
import duckdb
import pandas as pd
from listenBrainz import get_metadata, get_listens, RATE_LIMIT_DELAY

DB_PATH = "music-dashboard/sources/music/warehouse.duckdb"

PAGE_SIZE = int(os.environ.get("PAGE_SIZE", 1000))
OVERLAP_SECONDS = int(os.environ.get("OVERLAP_SECONDS", 2 * 24 * 3600))


def get_connection():
    return duckdb.connect(DB_PATH)

def ensure_schema(con):
    con.execute("""
        CREATE SEQUENCE IF NOT EXISTS seq_artist_id START 1;
        CREATE SEQUENCE IF NOT EXISTS seq_track_id START 1;
        CREATE SEQUENCE IF NOT EXISTS seq_scrobble_id START 1;

        CREATE TABLE IF NOT EXISTS artists (
            id INTEGER PRIMARY KEY DEFAULT nextval('seq_artist_id'),
            name VARCHAR UNIQUE NOT NULL
        );

        CREATE TABLE IF NOT EXISTS tracks (
            id INTEGER PRIMARY KEY DEFAULT nextval('seq_track_id'),
            artist_id INTEGER REFERENCES artists(id),
            name VARCHAR NOT NULL,
            album_name VARCHAR,
            duration_ms INTEGER,
            global_playcount INTEGER,
            UNIQUE(artist_id, name)
        );     
        
        CREATE TABLE IF NOT EXISTS scrobbles (
            id INTEGER PRIMARY KEY DEFAULT nextval('seq_scrobble_id'),
            track_id INTEGER REFERENCES tracks(id),
            timestamp BIGINT,
            is_loved BOOLEAN,
            UNIQUE(track_id, timestamp)
        );
    """)

    # Migration for existing DBs
    try:
        con.execute("ALTER TABLE tracks ADD COLUMN mbid VARCHAR")
    except Exception:
        pass


def load_caches(con):
    df_artists = con.execute("SELECT id, name FROM artists").fetchdf()
    df_tracks = con.execute("""
        SELECT t.id, t.name AS track_name, a.name AS artist_name 
        FROM tracks t JOIN artists a ON t.artist_id = a.id
    """).fetchdf()
    
    artist_cache = dict(zip(df_artists['name'], df_artists['id'])) if not df_artists.empty else {}
    
    track_cache = {}
    if not df_tracks.empty:
        for _, row in df_tracks.iterrows():
            track_cache[(row['artist_name'], row['track_name'])] = row['id']
            
    return artist_cache, track_cache

def get_scrobbles(username, from_ts=None, to_ts=None, page_size=PAGE_SIZE):
    """
    Incrementally fetch listens in fixed-size pages.

    Pages backwards from to_ts (or now) until reaching from_ts.
    Uses an in-memory set to deduplicate overlapping pages.
    """
    all_scrobbles = []
    seen = set()

    min_ts = int(from_ts) if from_ts is not None else 0
    max_ts = int(to_ts) if to_ts is not None else None

    print(f"Fetching listens for '{username}'")
    print(f"  min_ts: {min_ts}")
    print(f"  page_size: {page_size}")

    pages = 0

    while True:
        pages += 1

        # Page backwards using max_ts only. The API docs say not to combine
        # it with min_ts, so the lower bound is applied here instead.
        payload = get_listens(username, count=page_size, max_ts=max_ts)

        # A failed request must abort: storing only the newer pages would
        # move the watermark past the missing ones.
        if payload is None:
            raise RuntimeError(f"Fetching page {pages} failed; nothing was stored.")

        listens = payload.get("listens")
        if not listens:
            print("No more listens returned by API.")
            break

        # Oldest listen on THIS page (payload["oldest_listen_ts"] is the
        # oldest listen on the whole account).
        oldest_ts = min(l["listened_at"] for l in listens)
        before = len(seen)

        for l in listens:
            ts = l.get("listened_at")
            if ts is None or ts <= min_ts:
                continue

            tm = l.get("track_metadata", {})
            add_info = tm.get("additional_info", {})

            artist = tm.get("artist_name")
            track = tm.get("track_name")
            album = tm.get("release_name")
            mbid = add_info.get("recording_mbid")

            if not artist or not track:
                continue

            clean_artist = str(artist).strip()
            clean_track = str(track).strip()
            clean_album = str(album).strip() if album else None
            if clean_album == "":
                clean_album = None

            key = (ts, clean_artist, clean_track)
            if key in seen:
                continue
            seen.add(key)

            all_scrobbles.append({
                "artist": clean_artist,
                "track": clean_track,
                "album": clean_album,
                "timestamp": ts,
                "is_loved": False,
                "mbid": mbid
            })

        print(
            f"  page {pages}: fetched={len(listens)}, "
            f"oldest_ts={oldest_ts}, total={len(all_scrobbles)}"
        )

        if oldest_ts <= min_ts:
            print("Reached since_ts. Done.")
            break

        if len(seen) == before:
            print("No new listens on this page. Done.")
            break

        # max_ts is exclusive; +1 keeps listens sharing the boundary second.
        max_ts = oldest_ts + 1

        time.sleep(RATE_LIMIT_DELAY)

    return all_scrobbles


def resolve_dimensions(con, scrobbles, artist_cache, track_cache):
    new_artists = set()
    new_tracks = set()
    mbids_to_fetch = set()
    recent_albums = {}
    track_mbid_map = {}

    for s in scrobbles:
        track_key = (s["artist"], s["track"])

        if s.get("album") and track_key not in recent_albums:
            recent_albums[track_key] = s["album"]

        if s.get("mbid"):
            mbids_to_fetch.add(s["mbid"])
            if track_key not in track_mbid_map:
                track_mbid_map[track_key] = s["mbid"]

    for s in scrobbles:
        artist = s["artist"]
        track = s["track"]

        if artist not in artist_cache:
            new_artists.add(artist)

        track_key = (artist, track)
        if track_key not in track_cache:
            new_tracks.add(track_key)

    if new_artists:
        df_new_artists = pd.DataFrame({"name": list(new_artists)})
        con.execute(
            "INSERT OR IGNORE INTO artists (name) SELECT name FROM df_new_artists"
        )

    df_artists = con.execute("SELECT id, name FROM artists").fetchdf()
    artist_cache = dict(zip(df_artists['name'], df_artists['id']))

    # Bulk metadata fetch
    mbid_metadata = {}
    if mbids_to_fetch:
        print(f"Fetching metadata for {len(mbids_to_fetch)} unique MBIDs...")
        mbid_list = list(mbids_to_fetch)

        for i in range(0, len(mbid_list), 50):
            chunk = mbid_list[i:i + 50]
            meta = get_metadata(chunk)
            if meta:
                mbid_metadata.update(meta)
            time.sleep(RATE_LIMIT_DELAY)

    if new_tracks:
        track_metadata = []
        print(f"Processing {len(new_tracks)} new tracks...")

        for track_key in new_tracks:
            artist_name, track_name = track_key

            # O(1) lookup instead of scanning all scrobbles
            track_mbid = track_mbid_map.get(track_key)

            album_name = recent_albums.get(track_key)
            duration_ms = 0
            global_playcount = 0

            if track_mbid and track_mbid in mbid_metadata:
                meta = mbid_metadata[track_mbid]
                rec = meta.get("recording", {})
                duration_ms = rec.get("length") or 0

                if not album_name:
                    album_name = meta.get("release", {}).get("name")

            track_metadata.append({
                "artist_id": artist_cache.get(artist_name),
                "name": track_name,
                "album_name": album_name if album_name else None,
                "duration_ms": duration_ms,
                "global_playcount": global_playcount,
                "mbid": track_mbid
            })

        df_new_tracks = pd.DataFrame(track_metadata)
        df_new_tracks = df_new_tracks.where(pd.notnull(df_new_tracks), None)

        con.execute("""
            INSERT OR IGNORE INTO tracks
                (artist_id, name, album_name, duration_ms, global_playcount, mbid)
            SELECT * FROM df_new_tracks
        """)

    df_tracks = con.execute("""
        SELECT t.id, t.name AS track_name, a.name AS artist_name
        FROM tracks t JOIN artists a ON t.artist_id = a.id
    """).fetchdf()

    track_cache = {}
    for _, row in df_tracks.iterrows():
        track_cache[(row['artist_name'], row['track_name'])] = row['id']

    return track_cache


def store_scrobbles(con, scrobbles, track_cache):
    db_scrobbles = []

    for s in scrobbles:
        track_id = track_cache.get((s["artist"], s["track"]))
        if track_id:
            db_scrobbles.append({
                "track_id": track_id,
                "timestamp": s["timestamp"],
                "is_loved": s["is_loved"]
            })

    if db_scrobbles:
        df_scrobbles = pd.DataFrame(db_scrobbles)
        count_sql = "SELECT COUNT(*) FROM scrobbles"
        rows_before = con.execute(count_sql).fetchone()[0]
        con.execute("""
            INSERT OR IGNORE INTO scrobbles (track_id, timestamp, is_loved)
            SELECT * FROM df_scrobbles
        """)
        return con.execute(count_sql).fetchone()[0] - rows_before

    return 0


def parse_duration_to_ms(value):
    value = value.strip()
    if not value:
        return None

    if ":" in value:
        parts = value.split(":")
        try:
            if len(parts) == 2:
                minutes, seconds = map(int, parts)
                return (minutes * 60 + seconds) * 1000
            if len(parts) == 3:
                hours, minutes, seconds = map(int, parts)
                return (hours * 3600 + minutes * 60 + seconds) * 1000
        except ValueError:
            raise ValueError(f"Invalid duration: {value}")

    return int(value)


def get_top_missing_duration_artist(con, rank_by="plays"):
    if rank_by not in ("plays", "tracks"):
        rank_by = "plays"

    order_by = (
        "total_scrobbles DESC, missing_tracks DESC, a.name"
        if rank_by == "plays"
        else "missing_tracks DESC, total_scrobbles DESC, a.name"
    )

    query = f"""
        WITH missing_tracks AS (
            SELECT
                t.id AS track_id,
                t.artist_id,
                COUNT(s.id) AS scrobble_count
            FROM tracks t
            LEFT JOIN scrobbles s ON s.track_id = t.id
            WHERE t.duration_ms IS NULL OR t.duration_ms = 0
            GROUP BY t.id, t.artist_id
        )
        SELECT
            a.name AS artist_name,
            COUNT(m.track_id) AS missing_tracks,
            COALESCE(SUM(m.scrobble_count), 0) AS total_scrobbles
        FROM missing_tracks m
        JOIN artists a ON a.id = m.artist_id
        GROUP BY a.name
        ORDER BY {order_by}
        LIMIT 1
    """

    df = con.execute(query).fetchdf()
    return df.iloc[0] if not df.empty else None


def get_missing_tracks_for_artist(con, artist_name, limit=15):
    query = f"""
        WITH missing_tracks AS (
            SELECT
                t.id AS track_id,
                t.artist_id,
                t.name AS track_name,
                COUNT(s.id) AS scrobble_count
            FROM tracks t
            LEFT JOIN scrobbles s ON s.track_id = t.id
            WHERE t.duration_ms IS NULL OR t.duration_ms = 0
            GROUP BY t.id, t.artist_id, t.name
        )
        SELECT
            m.track_id AS id,
            m.track_name AS track_name,
            m.scrobble_count AS scrobble_count
        FROM missing_tracks m
        JOIN artists a ON a.id = m.artist_id
        WHERE a.name = ?
        ORDER BY m.scrobble_count DESC, m.track_name
        LIMIT {int(limit)}
    """
    return con.execute(query, [artist_name]).fetchdf()


def fix_missing_durations(con, limit=15, artist_name=None, rank_by="plays"):
    print("\n--- Fix Missing Track Durations by Artist ---")

    if artist_name is None:
        top_artist = get_top_missing_duration_artist(con, rank_by=rank_by)
        if top_artist is None:
            print("No missing durations found! Your data is clean.")
            return

        artist_name = str(top_artist["artist_name"])
        print(
            f"Selected artist: {artist_name} "
            f"({int(top_artist['missing_tracks'])} missing tracks, "
            f"{int(top_artist['total_scrobbles'])} plays)"
        )

    missing_tracks = get_missing_tracks_for_artist(con, artist_name, limit=limit)

    if missing_tracks.empty:
        print(f"No missing durations found for artist: {artist_name}")
        return

    print(f"Showing up to {limit} tracks for '{artist_name}'.")
    print("Enter time as mm:ss or hh:mm:ss.")
    print("Commands: blank/skip = skip, done = stop, q = quit.")

    for _, row in missing_tracks.iterrows():
        track_id = int(row["id"])
        track = row["track_name"]
        count = int(row["scrobble_count"])

        try:
            user_input = input(
                f"[{count} plays] {artist_name} - {track}\n > Duration: "
            ).strip()
        except EOFError:
            print("\nNo input available. Quitting.")
            return

        if user_input.lower() == "q":
            return
        if user_input.lower() in ("done", "d"):
            return
        if user_input.lower() in ("skip", "s", ""):
            continue

        try:
            duration_ms = parse_duration_to_ms(user_input)
            if duration_ms and duration_ms > 0:
                con.execute(
                    "UPDATE tracks SET duration_ms = ? WHERE id = ?",
                    [duration_ms, track_id]
                )
                print(f"   ✓ Updated to {duration_ms} ms\n")
            else:
                print("   ✗ Duration must be > 0. Skipped.\n")
        except ValueError:
            print("   ✗ Invalid input. Skipped.\n")


def get_last_scrobble_timestamp(con):
    result = con.execute("SELECT MAX(timestamp) FROM scrobbles").fetchone()
    return result[0] if result and result[0] is not None else None


def main():
    if len(sys.argv) < 2:
        sys.exit("Usage: python extract.py <listenbrainz_username> [from_ts] [to_ts]")

    username = sys.argv[1]

    with get_connection() as con:
        ensure_schema(con)

        if len(sys.argv) > 2:
            from_ts = int(sys.argv[2])
            print(f"Using explicit from_ts: {from_ts}")
        else:
            last_ts = get_last_scrobble_timestamp(con)
            if last_ts:
                from_ts = max(0, int(last_ts) - OVERLAP_SECONDS)
                print(
                    f"Latest stored listen: {last_ts}. "
                    f"Overlap: {OVERLAP_SECONDS}s. "
                    f"Fetching since: {from_ts}"
                )
            else:
                from_ts = 0
                print("No existing scrobbles. Starting full backfill from 0.")

        to_ts = int(sys.argv[3]) if len(sys.argv) > 3 else None

        scrobbles = get_scrobbles(
            username,
            from_ts=from_ts,
            to_ts=to_ts,
            page_size=PAGE_SIZE
        )

        if scrobbles:
            print(f"Fetched {len(scrobbles)} valid scrobbles. Resolving dimensions...")
            artist_cache, track_cache = load_caches(con)
            updated_track_cache = resolve_dimensions(
                con, scrobbles, artist_cache, track_cache
            )

            print("Storing scrobbles...")
            count = store_scrobbles(con, scrobbles, updated_track_cache)
            print(f"Successfully stored {count} new scrobbles for '{username}'.")

            fix_missing_durations(con, limit=15)
        else:
            print(f"No new scrobbles found for '{username}'.")


if __name__ == "__main__":
    main()