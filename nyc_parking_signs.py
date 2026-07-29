"""
NYC Parking Sign lookup for Brooklyn.

Pulls from NYC Open Data's "Parking Regulation Locations and Signs" dataset
(dataset id nfid-uabd), reprojects the sign coordinates from NY State Plane
(EPSG:2263, US survey feet) into lat/lon (EPSG:4326), caches the result
locally, and gives you a nearest-signs lookup plus a rough day/time parser
for street cleaning signs.

Setup:
    pip install requests pyproj

Usage:
    python nyc_parking_signs.py fetch          # pulls + caches Brooklyn signs
    python nyc_parking_signs.py near LAT LON   # nearest signs to a point
    python nyc_parking_signs.py ingest --sqlite signs.sqlite   # local DB (test)
    python nyc_parking_signs.py ingest --minimize signs.sqlite # static artifact + .gz
    python nyc_parking_signs.py ingest --token TOK             # -> Val Town
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, time as dtime
from pathlib import Path

import pygeohash
import requests

GEOHASH_PRECISION = 6


def compute_geohash6(lat, lon):
    """Geohash at precision 6 (~1.22km x 0.61km cell). Must match ngeohash
    (precision 6) used by the query val — see the parity test."""
    return pygeohash.encode(lat, lon, precision=GEOHASH_PRECISION)


CACHE_PATH = Path(__file__).parent / "signs_brooklyn.json"

# Brooklyn-wide bounding box, generously padded around the borough's extent
# (Greenpoint in the north down to Coney Island, Bay Ridge west to East New
# York). Acts as a sanity guard: any sign whose reprojected coords land well
# outside Brooklyn is bad source data and gets dropped.
BBOX_LAT = (40.560, 40.745)
BBOX_LON = (-74.060, -73.820)

SOCRATA_URL = "https://data.cityofnewyork.us/resource/nfid-uabd.json"


def _get_transformer():
    # Imported lazily so the rest of the module (parsing, distance math)
    # works without pyproj installed.
    from pyproj import Transformer
    # EPSG:2263 (NY Long Island State Plane, US ft) -> EPSG:4326 (lat/lon)
    return Transformer.from_crs("EPSG:2263", "EPSG:4326", always_xy=True)

DAY_NAMES = {
    "MON": "MONDAY", "MONDAY": "MONDAY",
    "TUE": "TUESDAY", "TUES": "TUESDAY", "TUESDAY": "TUESDAY",
    "WED": "WEDNESDAY", "WEDNESDAY": "WEDNESDAY",
    "THU": "THURSDAY", "THUR": "THURSDAY", "THURS": "THURSDAY", "THURSDAY": "THURSDAY",
    "FRI": "FRIDAY", "FRIDAY": "FRIDAY",
    "SAT": "SATURDAY", "SATURDAY": "SATURDAY",
    "SUN": "SUNDAY", "SUNDAY": "SUNDAY",
}

DAY_PATTERN = re.compile(
    r"\b(" + "|".join(sorted(DAY_NAMES, key=len, reverse=True)) + r")\b"
)
# Start may omit AM/PM (borrowed from the end); end must carry it. Both sides
# also accept the words MIDNIGHT (00:00) and NOON (12:00), which appear in
# night/midday sanitation signs like "MIDNIGHT-3AM" and "10:30AM-NOON". The
# separator is a dash or the word TO ("MIDNIGHT TO 3AM"). The \b guards keep
# NOON/TO from matching inside words like AFTERNOON.
TIME_PATTERN = re.compile(
    r"(\d{1,2}(?::\d{2})?\s*(?:AM|PM)?|\bMIDNIGHT\b|\bNOON\b)"
    r"\s*(?:-|\bTO\b)\s*"
    r"(\d{1,2}(?::\d{2})?\s*(?:AM|PM)|\bMIDNIGHT\b|\bNOON\b)",
    re.IGNORECASE,
)


def fetch_brooklyn_sanitation_signs():
    """Pull current, sanitation-related signs for Brooklyn from Socrata."""
    signs = []
    offset = 0
    limit = 5000
    where = (
        "borough='Brooklyn' AND record_type='Current' "
        "AND upper(sign_description) like '%SANITATION%'"
    )
    select = (
        ":id, order_number, on_street, side_of_street, "
        "sign_description, sign_x_coord, sign_y_coord"
    )
    while True:
        params = {
            "$select": select,
            "$where": where,
            "$limit": limit,
            "$offset": offset,
            "$order": ":id",
        }
        resp = requests.get(SOCRATA_URL, params=params, timeout=30)
        resp.raise_for_status()
        batch = resp.json()
        if not isinstance(batch, list):
            raise RuntimeError(f"Socrata API returned unexpected response: {batch}")
        if not batch:
            break
        signs.extend(batch)
        offset += limit
        if len(batch) < limit:
            break
    return signs


def reproject_and_filter(signs):
    """Add lat/lon to each sign, keep only ones inside the Brooklyn bbox."""
    transformer = _get_transformer()
    out = []
    for s in signs:
        x = s.get("sign_x_coord")
        y = s.get("sign_y_coord")
        if not x or not y:
            continue
        try:
            lon, lat = transformer.transform(float(x), float(y))
        except (ValueError, TypeError):
            continue
        if not (BBOX_LAT[0] <= lat <= BBOX_LAT[1] and BBOX_LON[0] <= lon <= BBOX_LON[1]):
            continue
        s["lat"] = lat
        s["lon"] = lon
        out.append(s)
    return out


def _minutes_since_midnight(t):
    """datetime.time -> minutes since midnight, or None."""
    return None if t is None else t.hour * 60 + t.minute


def build_ingest_rows(signs):
    """Turn reprojected+filtered Socrata signs into the row shape the ingest
    writes. Rows missing Socrata's ':id' are skipped (can't key them). Rows
    whose ':id' duplicates one already seen in this call are also skipped
    (first occurrence wins) so a duplicate socrata_id can't hit the
    UNIQUE constraint and abort the ingest batch.

    The schedule is parsed to typed columns HERE (once, at ingest) rather than
    on every request in the query val: `days` as a normalized CSV of full
    weekday names, `start_min`/`end_min` as minutes since midnight (with the
    meridiem inference already resolved), and `parse_status` for data-quality
    visibility ('ok' | 'no_days' | 'no_time')."""
    rows = []
    seen_ids = set()
    for s in signs:
        socrata_id = s.get(":id")
        if not socrata_id:
            continue
        if socrata_id in seen_ids:
            continue
        seen_ids.add(socrata_id)
        schedule = parse_schedule(s.get("sign_description"))
        start_t, end_t = parsed_window(schedule)
        start_min = _minutes_since_midnight(start_t)
        end_min = _minutes_since_midnight(end_t)
        if not schedule["days"]:
            parse_status = "no_days"
        elif start_min is None or end_min is None:
            parse_status = "no_time"
        else:
            parse_status = "ok"
        rows.append({
            "socrata_id": socrata_id,
            "order_number": s.get("order_number"),
            "on_street": s.get("on_street"),
            "side_of_street": s.get("side_of_street"),
            "sign_description": s.get("sign_description"),
            "lat": s["lat"],
            "lon": s["lon"],
            "geohash6": compute_geohash6(s["lat"], s["lon"]),
            "days": ",".join(schedule["days"]),
            "start_min": start_min,
            "end_min": end_min,
            "parse_status": parse_status,
        })
    return rows


VALTOWN_SQLITE_BATCH_URL = "https://api.val.town/v1/sqlite/batch"

CREATE_TABLE_SQL = """CREATE TABLE IF NOT EXISTS parking_signs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  socrata_id TEXT UNIQUE NOT NULL,
  order_number TEXT,
  on_street TEXT,
  side_of_street TEXT,
  sign_description TEXT,
  lat REAL,
  lon REAL,
  geohash6 TEXT,
  days TEXT,
  start_min INTEGER,
  end_min INTEGER,
  parse_status TEXT,
  ingested_at TEXT
)"""
CREATE_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_geohash ON parking_signs(geohash6)"
INSERT_SQL = (
    "INSERT INTO parking_signs "
    "(socrata_id, order_number, on_street, side_of_street, sign_description, "
    "lat, lon, geohash6, days, start_min, end_min, parse_status, ingested_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def sqlite_batch(statements, token):
    """Run a list of {'sql','args'} statements atomically via the Val Town
    SQLite REST API."""
    resp = requests.post(
        VALTOWN_SQLITE_BATCH_URL,
        json={"statements": statements},
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json()


def _insert_statement(row, ingested_at):
    return {
        "sql": INSERT_SQL,
        "args": [
            row["socrata_id"], row["order_number"], row["on_street"],
            row["side_of_street"], row["sign_description"],
            row["lat"], row["lon"], row["geohash6"],
            row["days"], row["start_min"], row["end_min"], row["parse_status"],
            ingested_at,
        ],
    }


def ingest_full_replace(rows, token, ingested_at, chunk_size=100):
    """Atomic-ish full replace: schema + DELETE go in the first batch alongside
    the first chunk of INSERTs; remaining INSERTs follow in chunked batches."""
    inserts = [_insert_statement(r, ingested_at) for r in rows]
    batches = 0
    # First batch: ensure schema, wipe, and the first chunk of inserts (all atomic).
    first_chunk = inserts[:chunk_size]
    setup = [
        {"sql": CREATE_TABLE_SQL, "args": []},
        {"sql": CREATE_INDEX_SQL, "args": []},
        {"sql": "DELETE FROM parking_signs", "args": []},
    ]
    sqlite_batch(setup + first_chunk, token)
    batches += 1
    print(f"  batch 1: schema + delete + {len(first_chunk)} inserts")
    # Remaining chunks.
    for start in range(chunk_size, len(inserts), chunk_size):
        chunk = inserts[start:start + chunk_size]
        sqlite_batch(chunk, token)
        batches += 1
        print(f"  batch {batches}: {len(chunk)} inserts")
    return {"batches": batches, "rows_sent": len(rows)}


def write_rows_to_sqlite(conn, rows, ingested_at):
    """Full-replace parking_signs in a local sqlite3 connection with `rows`.
    Mirrors ingest_full_replace's schema + delete + insert (same SQL constants),
    but against a local DB instead of the Val Town REST API. Used by the local
    queryability harness (val_lib/local_query.ts); never touches production."""
    with conn:  # single transaction: commits on success, rolls back on error
        conn.execute(CREATE_TABLE_SQL)
        conn.execute(CREATE_INDEX_SQL)
        conn.execute("DELETE FROM parking_signs")
        conn.executemany(
            INSERT_SQL,
            [_insert_statement(r, ingested_at)["args"] for r in rows],
        )
    return {"rows_sent": len(rows)}


def ingest_full_replace_local(rows, sqlite_path, ingested_at):
    """Open `sqlite_path` and full-replace parking_signs with `rows`."""
    import sqlite3
    conn = sqlite3.connect(sqlite_path)
    try:
        return write_rows_to_sqlite(conn, rows, ingested_at)
    finally:
        conn.close()


# Static hosting artifact: only the columns the query val reads, no ingest
# bookkeeping (id/socrata_id/order_number/parse_status), and ingested_at kept
# once in a meta table instead of repeated on every row. Table name stays
# `parking_signs` so parking_score.val.ts's query is unchanged.
MIN_CREATE_TABLE_SQL = """CREATE TABLE parking_signs (
  geohash6 TEXT,
  lat REAL,
  lon REAL,
  on_street TEXT,
  side_of_street TEXT,
  sign_description TEXT,
  days TEXT,
  start_min INTEGER,
  end_min INTEGER
)"""
MIN_INSERT_SQL = (
    "INSERT INTO parking_signs "
    "(geohash6, lat, lon, on_street, side_of_street, sign_description, "
    "days, start_min, end_min) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def write_minimized_sqlite(rows, path, ingested_at):
    """Write a minimized, VACUUMed static SQLite artifact to `path` (for hosting
    on GitHub Pages), and a gzip of it at `path + '.gz'`. Returns byte sizes."""
    import sqlite3
    import gzip
    import shutil
    if os.path.exists(path):
        os.remove(path)
    conn = sqlite3.connect(path)
    try:
        with conn:  # single transaction for the writes
            conn.execute(MIN_CREATE_TABLE_SQL)
            conn.execute("CREATE INDEX idx_geohash ON parking_signs(geohash6)")
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.executemany(MIN_INSERT_SQL, [
                (r["geohash6"], r["lat"], r["lon"], r["on_street"],
                 r["side_of_street"], r["sign_description"],
                 r["days"], r["start_min"], r["end_min"])
                for r in rows
            ])
            conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                [("ingested_at", ingested_at), ("row_count", str(len(rows)))],
            )
        conn.isolation_level = None  # VACUUM can't run inside a transaction
        conn.execute("VACUUM")
    finally:
        conn.close()
    gz_path = path + ".gz"
    with open(path, "rb") as f, gzip.open(gz_path, "wb", compresslevel=9) as g:
        shutil.copyfileobj(f, g)
    return {
        "rows": len(rows),
        "sqlite_bytes": os.path.getsize(path),
        "gz_bytes": os.path.getsize(gz_path),
    }


def ingest_command(argv):
    from datetime import timezone
    parser = argparse.ArgumentParser(prog="nyc_parking_signs.py ingest")
    parser.add_argument("--token", default=os.environ.get("VALTOWN_API_TOKEN"))
    parser.add_argument("--chunk-size", type=int, default=100)
    parser.add_argument(
        "--sqlite",
        help="Write to this local SQLite file instead of Val Town "
             "(for local queryability testing before touching production).",
    )
    parser.add_argument(
        "--minimize", metavar="PATH",
        help="Write a minimized, gzipped static SQLite artifact to PATH "
             "(and PATH.gz) for hosting on GitHub Pages. No upload.",
    )
    args = parser.parse_args(argv)
    if not args.sqlite and not args.minimize and not args.token:
        print("Missing token: pass --token or set VALTOWN_API_TOKEN "
              "(or --sqlite PATH / --minimize PATH for local output)")
        sys.exit(1)
    print("Fetching Brooklyn sanitation signs from NYC Open Data...")
    raw = fetch_brooklyn_sanitation_signs()
    print(f"  {len(raw)} raw sanitation signs in Brooklyn")
    filtered = reproject_and_filter(raw)
    print(f"  {len(filtered)} signs inside the Brooklyn bounding box")
    rows = build_ingest_rows(filtered)
    from collections import Counter
    status_counts = Counter(r["parse_status"] for r in rows)
    print(f"  parse status: {dict(status_counts)}")
    ingested_at = datetime.now(timezone.utc).isoformat()
    if args.minimize:
        summary = write_minimized_sqlite(rows, args.minimize, ingested_at)
        print(f"  wrote {args.minimize}: {summary['sqlite_bytes']/1e6:.1f} MB "
              f"-> {summary['gz_bytes']/1e6:.1f} MB gzipped ({args.minimize}.gz)")
    elif args.sqlite:
        print(f"  full-replacing {len(rows)} rows in local SQLite {args.sqlite}")
        summary = ingest_full_replace_local(rows, args.sqlite, ingested_at)
    else:
        print(f"  full-replacing {len(rows)} rows in Val Town SQLite")
        summary = ingest_full_replace(rows, args.token, ingested_at, chunk_size=args.chunk_size)
    print(f"Done: {summary}")


def parse_schedule(description):
    """Best-effort extraction of days + time window from a sign description."""
    if not description:
        return {"days": [], "start": None, "end": None, "raw": description}
    upper = description.upper()
    days = sorted(set(DAY_NAMES[d] for d in DAY_PATTERN.findall(upper)),
                  key=list(DAY_NAMES.values()).index)
    time_match = TIME_PATTERN.search(upper)
    start, end = (time_match.group(1), time_match.group(2)) if time_match else (None, None)
    return {"days": days, "start": start, "end": end, "raw": description}


def fetch_and_cache():
    print("Fetching Brooklyn sanitation signs from NYC Open Data...")
    raw = fetch_brooklyn_sanitation_signs()
    print(f"  {len(raw)} raw sanitation signs in Brooklyn")
    filtered = reproject_and_filter(raw)
    print(f"  {len(filtered)} signs fall inside the Brooklyn bounding box")
    CACHE_PATH.write_text(json.dumps(filtered, indent=2))
    print(f"Cached to {CACHE_PATH}")


def load_cache():
    if not CACHE_PATH.exists():
        print("No cache found. Run `python nyc_parking_signs.py fetch` first.")
        sys.exit(1)
    return json.loads(CACHE_PATH.read_text())


def haversine_ft(lat1, lon1, lat2, lon2):
    from math import radians, sin, cos, sqrt, atan2
    R_ft = 20925721.0  # Earth radius in feet
    p1, p2 = radians(lat1), radians(lat2)
    dphi = radians(lat2 - lat1)
    dlambda = radians(lon2 - lon1)
    a = sin(dphi / 2) ** 2 + cos(p1) * cos(p2) * sin(dlambda / 2) ** 2
    return 2 * R_ft * atan2(sqrt(a), sqrt(1 - a))


def nearest_signs(lat, lon, radius_ft=150, limit=5):
    signs = load_cache()
    scored = []
    for s in signs:
        d = haversine_ft(lat, lon, s["lat"], s["lon"])
        if d <= radius_ft:
            scored.append((d, s))
    scored.sort(key=lambda t: t[0])
    results = []
    for d, s in scored[:limit]:
        schedule = parse_schedule(s.get("sign_description"))
        results.append({
            "distance_ft": round(d, 1),
            "on_street": s.get("on_street"),
            "from_street": s.get("from_street"),
            "to_street": s.get("to_street"),
            "side_of_street": s.get("side_of_street"),
            "schedule": schedule,
        })
    return results


def parse_time_str(s, fallback_meridiem=None):
    """Parse '8AM', '8:30AM', '10PM' etc into a datetime.time. Returns None
    if there's no way to resolve AM/PM."""
    if not s:
        return None
    word = s.strip().upper()
    if word == "MIDNIGHT":
        return dtime(0, 0)
    if word == "NOON":
        return dtime(12, 0)
    m = re.match(r"(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?", s.strip(), re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    meridiem = (m.group(3) or fallback_meridiem)
    if meridiem is None:
        return None
    meridiem = meridiem.upper()
    if meridiem == "AM":
        if hour == 12:
            hour = 0
    else:
        if hour != 12:
            hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return dtime(hour, minute)


def parsed_window(schedule):
    """Resolve schedule['start']/['end'] strings into actual time objects.
    Start often omits AM/PM (e.g. '4-7PM'), so it borrows the end's
    meridiem, then flips it if that produces start > end."""
    end_t = parse_time_str(schedule.get("end"))
    if end_t is None:
        return None, None
    fallback = "AM" if end_t.hour < 12 else "PM"
    start_t = parse_time_str(schedule.get("start"), fallback_meridiem=fallback)
    if start_t is None:
        return None, end_t
    if start_t > end_t:
        # e.g. schedule crosses noon and our fallback guessed wrong
        flipped = "PM" if fallback == "AM" else "AM"
        alt = parse_time_str(schedule.get("start"), fallback_meridiem=flipped)
        if alt is not None and alt <= end_t:
            start_t = alt
    return start_t, end_t


def classify_sign(schedule, now_dt):
    """Returns one of: not_today, unparsed, active_now, later_today, passed_today."""
    days = schedule.get("days") or []
    if not days:
        return "unparsed"
    today_name = now_dt.strftime("%A").upper()
    if today_name not in days:
        return "not_today"
    start_t, end_t = parsed_window(schedule)
    if start_t is None or end_t is None:
        return "unparsed"
    now_t = now_dt.time()
    if start_t <= now_t <= end_t:
        return "active_now"
    elif now_t < start_t:
        return "later_today"
    else:
        return "passed_today"


def signs_in_radius(lat, lon, radius_ft=200):
    """All cached signs within radius_ft of a point, nearest first."""
    signs = load_cache()
    scored = []
    for s in signs:
        d = haversine_ft(lat, lon, s["lat"], s["lon"])
        if d <= radius_ft:
            scored.append((d, s))
    scored.sort(key=lambda t: t[0])
    return scored


def score_location(lat, lon, radius_ft=200, now=None):
    """Percent of nearby signs that are active_now vs later_today, out of
    all signs found within radius_ft. 'Passed_today' signs (before now)
    are excluded from both, per your rule that they shouldn't count."""
    now = now or datetime.now()
    scored = signs_in_radius(lat, lon, radius_ft)
    total = len(scored)
    buckets = {"active_now": [], "later_today": [], "passed_today": [],
               "not_today": [], "unparsed": []}
    for d, s in scored:
        schedule = parse_schedule(s.get("sign_description"))
        status = classify_sign(schedule, now)
        buckets[status].append({
            "distance_ft": round(d, 1),
            "on_street": s.get("on_street"),
            "side_of_street": s.get("side_of_street"),
            "schedule": schedule,
        })

    def pct(n):
        return round(100 * n / total, 1) if total else 0.0

    return {
        "checked_at": now.isoformat(timespec="minutes"),
        "weekday": now.strftime("%A"),
        "radius_ft": radius_ft,
        "total_signs": total,
        "pct_active_now": pct(len(buckets["active_now"])),
        "pct_later_today": pct(len(buckets["later_today"])),
        "pct_no_restriction_today": pct(
            len(buckets["not_today"]) + len(buckets["passed_today"])
        ),
        "counts": {k: len(v) for k, v in buckets.items()},
        "details": buckets,
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    cmd = sys.argv[1]
    if cmd == "fetch":
        fetch_and_cache()
    elif cmd == "near":
        lat, lon = float(sys.argv[2]), float(sys.argv[3])
        for r in nearest_signs(lat, lon):
            print(json.dumps(r, indent=2))
    elif cmd == "score":
        lat, lon = float(sys.argv[2]), float(sys.argv[3])
        radius = float(sys.argv[4]) if len(sys.argv) > 4 else 200
        result = score_location(lat, lon, radius_ft=radius)
        summary = {k: v for k, v in result.items() if k != "details"}
        print(json.dumps(summary, indent=2))
    elif cmd == "ingest":
        ingest_command(sys.argv[2:])
    else:
        print(__doc__)
