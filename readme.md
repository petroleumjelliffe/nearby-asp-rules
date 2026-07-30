# Spec: Precomputed, indexed storage for NYC parking sign lookup

> **This is the original design spec, kept for context on why the system is
> shaped the way it is. It is not a description of the current system.**
> The ingest/parsing half was built roughly as specced (at precision 6, over a
> Brooklyn-wide bbox rather than 11220). The delivery half was not: Components
> 2 and 3 below describe an authenticated Val Town ingest endpoint writing to
> Val Town SQLite, and neither exists. The ingest instead emits a static
> SQLite artifact published to GitHub Pages, which the query val reads via
> sql.js. See `CLAUDE.md` for the architecture as built.

## Context

We have a working prototype (`parking_score.val.ts`, deployed at
`https://nearby-asp-rules.val.run/`) that, on every request:

1. Fetches Brooklyn sanitation-related parking signs from NYC Open Data
   (Socrata dataset `nfid-uabd`), filtered client-side to an 11220 bounding
   box
2. Reprojects each sign's coordinates from NY State Plane (EPSG:2263) to
   lat/lon using `proj4`
3. Caches the result in an in-memory variable for the life of the Val Town
   container
4. On each request, computes haversine distance from the query point to
   every cached sign, classifies each by day/time, and returns a summary

This works, but the sign data is static (DOT updates it infrequently, not
daily), so doing the fetch + reprojection on every cold start is wasted
work, and the `$where` filter using `upper(sign_description) like
'%SANITATION%'` is slow since it isn't indexed.

## Goal

Move the fetch + reprojection to a one-time (or periodically re-run) local
ingest step, store the finished, indexed data in Val Town's SQLite, and
have the live endpoint query SQLite instead of Socrata on every request.

## Non-goals

- No change to the public query API's request/response shape (`?lat=&lon=&radius=`
  in, same JSON shape out), aside from removing fields that no longer apply
- No expansion beyond Brooklyn / the current bounding box in this pass
  (as built, the bbox *did* widen from the 11220 box to Brooklyn-wide —
  ~90k signs; still one borough, so multi-borough remains untouched)
- No auth on the read endpoint (stays public, as today)
- Not solving multi-borough support, that's a future consideration once this works

## Architecture

**Two pieces:**

1. **Local ingest script** (runs on Pete's desktop, not scheduled): fetches
   from Socrata, reprojects, computes a geohash/grid cell per sign, and
   pushes the finished rows to Val Town via a new ingest endpoint.
2. **Val Town SQLite + two HTTP vals**: an ingest endpoint that accepts the
   pushed rows and writes them to SQLite, and the existing live query
   endpoint rewritten to read from SQLite instead of fetching Socrata.

### Why push from desktop rather than have a scheduled val do the fetch

The existing Socrata query is slow specifically because of the
`upper(...) like '%...%'` filter. Running it locally on desktop first
means we can debug/inspect the raw data before it goes anywhere permanent,
and avoids adding a cron val that silently fails without anyone noticing
(no monitoring set up for that yet).

## Data model

SQLite table `parking_signs`:

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PRIMARY KEY | autoincrement |
| `socrata_id` | TEXT UNIQUE | Socrata `:id`, dedup key |
| `order_number` | TEXT | from Socrata |
| `on_street` | TEXT | |
| `side_of_street` | TEXT | |
| `sign_description` | TEXT | raw text, kept for display + re-parse |
| `lat` | REAL | reprojected |
| `lon` | REAL | reprojected |
| `geohash6` | TEXT | geohash at precision 6 (~1.2km x 0.6km cell), indexed |
| `days` | TEXT | schedule parsed at ingest: CSV of full weekday names, e.g. `TUESDAY,FRIDAY` |
| `start_min` | INTEGER | window start, minutes since midnight (meridiem resolved); NULL if unparsed |
| `end_min` | INTEGER | window end, minutes since midnight; NULL if unparsed |
| `parse_status` | TEXT | `ok` \| `no_days` \| `no_time` (data-quality) |
| `ingested_at` | TEXT | ISO timestamp of ingest run |

The schedule (`days`/`start_min`/`end_min`) is parsed once at ingest, not per
request; the query val just reads these typed columns and compares.

Index: `CREATE INDEX idx_geohash ON parking_signs(geohash6)`

Note: precision 6 (~1.22km x 0.61km cell). The spec originally guessed
precision 5; 6 was settled on during implementation, since the center cell plus
its 8 neighbors still guarantees coverage out to ~2000ft — comfortably past the
intended query radius — while keeping each cell's candidate set an order of
magnitude smaller.

## Component 1: Local ingest script

Language: reuse/extend the existing `nyc_parking_signs.py` (already fetches
Brooklyn sanitation signs, filters to the 11220 bbox, and reprojects via
`pyproj`, this logic is tested and working, don't rewrite it from scratch).

Add:
- A geohash computation per sign (use the `pygeohash` or `python-geohash`
  library, precision 6)
- A push step: POST the finished rows as JSON to the new Val Town ingest
  endpoint (see Component 2), in batches if needed to stay under Val Town's
  request size limits
- Idempotency: re-running ingest should upsert on `order_number`, not
  create duplicates

CLI usage should stay consistent with the existing script:
```
python nyc_parking_signs.py ingest --push-url https://<ingest-val>.web.val.run/ingest --token <shared-secret>
```

## Component 2: Val Town ingest endpoint

New HTTP val, separate from the query endpoint. Requires a shared-secret
token (passed as a header or query param, compared against a Val Town
environment variable) since this is a write path and the current setup has
no auth anywhere, an open write endpoint is not acceptable even for a
personal project.

Behavior:
- Reject requests missing or mismatching the token (401)
- Accept a JSON array of sign rows
- Upsert into SQLite keyed on `order_number`
- Return a count of rows inserted/updated

## Component 3: Rewritten query val

Same public URL and response shape as today (`checked_at_utc`,
`checked_at_nyc`, `weekday`, `asp_suspended_today`, `pct_active_now`,
`pct_later_today`, `total_signs`, `counts`, `details`), but internally:

1. Check `ASP_SUSPENDED_2026` first, same as today, short-circuit if suspended
   (this logic is already correct, port as-is)
2. Compute the geohash6 cell for the query lat/lon, plus its 8 neighbors
3. `SELECT * FROM parking_signs WHERE geohash6 IN (...)` instead of scanning
   an in-memory array
4. Run haversine distance on that (much smaller) candidate set to apply the
   precise radius filter
5. Classify each remaining sign with `classifySign`/`parsedWindow`/
   `parseTimeStr`/`nyNow` exactly as implemented in the current
   `parking_score.val.ts`, this logic is already tested against synthetic
   cases and should be ported unchanged, not reimplemented
6. Keep the CORS header (`Access-Control-Allow-Origin: *`) and `OPTIONS`
   handling from the current version, since the browser artifact depends on it

Remove: `fetchAndCacheSigns`, the module-level `cache` variable, the
`proj4` import and reprojection logic, and the Socrata `$where` query
entirely, none of this belongs in the hot path anymore.

## Acceptance criteria

- [ ] Local ingest script runs standalone, produces the same sign count and
      coordinates as the current script's `signs_11220.json` cache (spot
      check 3-5 known intersections against the old output)
- [ ] Ingest endpoint rejects requests with a missing/wrong token
- [ ] Ingest endpoint upserts correctly, running ingest twice does not
      duplicate rows (check `SELECT COUNT(*)` before/after a repeat run)
- [ ] Query endpoint returns identical results to the current live val for
      at least 3 test coordinates around Sunset Park, at both a time when
      signs are active and a time when they're not
- [ ] Query endpoint response time drops meaningfully on a cold start
      compared to the current version (no Socrata round-trip or proj4 loop
      on the request path)
- [ ] ASP suspension check still returns correctly for a known suspended
      date (e.g. `2026-07-23`, Tisha B'Av)
- [ ] CORS header still present, confirm the existing browser artifact
      still successfully calls the endpoint end to end

## Open questions (resolved)

- ~~Geohash precision 5 is a starting guess, engineering should confirm cell
  size comfortably covers a 750ft-1000ft radius query without needing more
  than the 8 immediate neighbors, adjust precision if not~~ — settled at
  precision 6; center cell + 8 neighbors covers ~2000ft. Parity between
  `pygeohash` (ingest) and `ngeohash` (query) is enforced by a fixture test.
- ~~Should the ingest endpoint's shared-secret token live in a Val Town
  environment variable or be passed some other way~~ — moot. The ingest
  endpoint was never built; the dataset is published as a static file to
  GitHub Pages instead, so there's no write path to authenticate.



# TODO
* heatmap for current time, showing problematic neighborhoods
* show prevalence of metered parking vs. non-metered — **needs a re-ingest, not
  just a query.** `fetch_brooklyn_sanitation_signs` filters the source dataset
  to `sign_description like '%SANITATION%'`, so meter regulations (separate sign
  records on the same block face) never land in the DB: zero rows in the current
  90k-row artifact match `%METER%`, and no column encodes meter status. Would
  mean widening the fetch to pull meter descriptions as a second class of row,
  then joining them to sanitation signs on `on_street` + `side_of_street` (or by
  proximity) to label a block face metered. Schema change + republish.

## Cleanup / loose ends

Left over from the GitHub-Pages + sql.js migration (see CLAUDE.md for current
architecture — the val no longer uses Val Town SQLite):

* **Drop the dead Val Town SQLite `parking_signs` table.** The val reads the
  GitHub-hosted `docs/signs.sqlite.gz` now; the old org-scoped Val Town table
  is orphaned. Harmless but worth dropping to avoid confusion.
* **Move `docs/superpowers/` out of the Pages-served path.** `docs/` is the
  Pages root, so the dated design specs/plans under `docs/superpowers/` are
  publicly reachable. Relocate to a non-published path (e.g. repo-root
  `specs/`) if they shouldn't be public.
* **Val sync is manual.** `parking_score.val.ts` here and the deployed val's
  `main.ts` are kept in sync by hand. Data refreshes don't touch the val, but
  any logic change means editing both. Consider a deploy step or single source
  of truth.